"""Bounded HTTP download workers with one live, aggregate payload rate gate.

Only the coordinator writes the quota ledger. All workers share its reservation;
unfinished file ranges survive pause/retry without treating a byte count as an
offset into a partially completed parallel batch.
"""
import inspect
import math
import random
import re
import socket
import tempfile
import threading
import time
from urllib.parse import urljoin
from compat import traffic_scheduler as engine
from .core import Error, configuration, read_json, write_json


def batch_bytes(rate, connections, seconds=8):
    cap = engine.PIECE if connections == 1 else 256 * 1024 * 1024
    return min(cap, max(1, int(rate * 125000 * seconds)))


def recommended_rcvbuf(rate_mbps):
    if rate_mbps <= 2:
        return 8 * 1024
    if rate_mbps <= 5:
        return 16 * 1024
    if rate_mbps <= 10:
        return 24 * 1024
    return engine.BLOCK


def recommended_concurrency(rate_mbps, max_concurrency, adaptive=True):
    if not adaptive:
        return max_concurrency
    if rate_mbps <= 5:
        return min(max_concurrency, 1)
    if rate_mbps <= 10:
        return min(max_concurrency, 2)
    return max_concurrency


def _connect_network(network, url, region, rcvbuf=None):
    connect_fn = network.connect
    try:
        params = inspect.signature(connect_fn).parameters
        accepts_rcvbuf = 'rcvbuf' in params or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    except (TypeError, ValueError):
        accepts_rcvbuf = False
    if accepts_rcvbuf:
        return connect_fn(url, region, rcvbuf=rcvbuf)
    return connect_fn(url, region)


def cooldown_state(directory):
    record = read_json(directory / 'cooldown.json', {})
    if not isinstance(record, dict):
        raise Error('下载间隔记录无效，拒绝跳过等待')
    value = record.get('until', 0)
    if type(value) not in (float, int) or not math.isfinite(value) or value < 0:
        raise Error('下载间隔记录无效，拒绝跳过等待')
    slow = record.get('consecutive_slow_batches', 0)
    retries = record.get('consecutive_transient_retries', 0)
    if type(slow) is not int or slow < 0:
        slow = 0
    if type(retries) is not int or retries < 0:
        retries = 0
    reason = record.get('reason', 'normal')
    if not isinstance(reason, str) or not reason:
        reason = 'normal'
    detail = record.get('detail', '')
    if not isinstance(detail, str):
        detail = ''
    return {
        'until': value,
        'delay_seconds': record.get('delay_seconds', 0),
        'finished_at': record.get('finished_at', 0),
        'reason': reason,
        'detail': detail,
        'consecutive_slow_batches': slow,
        'consecutive_transient_retries': retries,
        'last_effective_mbps': record.get('last_effective_mbps'),
        'last_target_mbps': record.get('last_target_mbps'),
    }


def cooldown_until(directory):
    return cooldown_state(directory)['until']


class TransferError(OSError):
    attempts_exhausted = True
    def __init__(self, cause):
        super().__init__('并行下载失败（已计入实际接收量）: ' + str(cause))
        self.original = cause
        self.status = getattr(cause, 'status', None)
        self.retry_after = getattr(cause, 'retry_after', 0)


class BandwidthMonitor:
    """Read-only /proc/net/dev bidirectional TX+RX bandwidth sampler for shared links."""
    def __init__(self, ctx, clock=time.monotonic, sample_interval=1.0):
        self.ctx = ctx
        self.clock = clock
        self.sample_interval = sample_interval
        self.last_stamp = None
        self.last_rx = 0
        self.last_tx = 0
        self.last_self_bytes = 0
        self.nic_tx_mbps = 0.0
        self.nic_rx_mbps = 0.0
        self.nic_total_mbps = 0.0
        self.external_mbps = 0.0
        self.available_mbps = None
        self.unavailable_logged = False

    def sample(self, item, self_bytes):
        if item.get('link_mbps') is None:
            self.available_mbps = None
            return None
        stamp = self.clock()
        if self.last_stamp is not None and stamp - self.last_stamp < self.sample_interval:
            return self.available_mbps
        from . import ratio
        try:
            counters = ratio.read_counters(self.ctx, item.get('ratio_interface', 'auto'))
        except (Error, OSError) as exc:
            if not self.unavailable_logged:
                engine.log('双向带宽动态采样不可用，已回退静态预留上限：{}'.format(exc))
                self.unavailable_logged = True
            self.available_mbps = None
            return None
        if self.last_stamp is None:
            self.last_stamp = stamp
            self.last_rx = counters['rx']
            self.last_tx = counters['tx']
            self.last_self_bytes = self_bytes
            return None
        dt = stamp - self.last_stamp
        if dt <= 0:
            return self.available_mbps
        drx = max(0, counters['rx'] - self.last_rx)
        dtx = max(0, counters['tx'] - self.last_tx)
        dself = max(0, self_bytes - self.last_self_bytes)
        self.last_stamp = stamp
        self.last_rx = counters['rx']
        self.last_tx = counters['tx']
        self.last_self_bytes = self_bytes
        self.nic_rx_mbps = drx * 8.0 / (dt * 1e6)
        self.nic_tx_mbps = dtx * 8.0 / (dt * 1e6)
        self.nic_total_mbps = self.nic_rx_mbps + self.nic_tx_mbps
        # Subtract our own payload RX (with ~5% protocol overhead) to isolate external business TX+RX.
        self_rx_mbps = dself * 8.0 * 1.05 / (dt * 1e6)
        external_rx_mbps = max(0.0, self.nic_rx_mbps - self_rx_mbps)
        self.external_mbps = self.nic_tx_mbps + external_rx_mbps
        static_cap = max(0.01, item['link_mbps'] - item['reserve_mbps'])
        floor = min(0.05, static_cap)
        self.available_mbps = max(floor, item['link_mbps'] - item['reserve_mbps'] - self.external_mbps)
        return self.available_mbps


class RateGate:
    """Pre-read token bucket; no startup credit and no per-connection allowance."""
    def __init__(self, settings, clock=time.monotonic, sleep=time.sleep):
        self.settings, self.clock, self.sleep = settings, clock, sleep
        self.lock = threading.RLock()
        self.tokens = 0.0
        self.previous_rate = None
        self.updated = clock()

    def acquire(self, maximum):
        with self.lock:
            while True:
                rate = self.settings()['rate'] * 125000
                stamp = self.clock()
                # A changed ceiling never inherits credit accumulated at an old rate.
                if self.previous_rate != rate:
                    self.tokens = 0.0
                else:
                    self.tokens = min(max(1, rate * 0.05), self.tokens + max(0, stamp - self.updated) * rate)
                self.previous_rate, self.updated = rate, stamp
                amount = min(maximum, 16384, max(1, int(rate * 0.025)))
                if self.tokens >= amount:
                    self.tokens -= amount
                    return amount
                self.sleep(min(0.05, max(0.001, (amount - self.tokens) / rate)))


class Session:
    def __init__(self, ctx, mbps=None, legacy=False, pending=None):
        from .traffic import effective_rate, validate
        self.ctx, self.ceiling, self.legacy = ctx, mbps, legacy
        self.initial = validate(configuration(ctx)['traffic'])
        self.mode = self.initial.get('download_mode', 'file')
        self.pending = pending or []
        if any(not isinstance(r, list) or len(r) != 2 or any(type(n) is not int for n in r)
               or r[0] < 0 or r[1] <= 0 for r in self.pending):
            raise Error('任务未完成分段记录无效')
        self.cached = None
        self.checked = -math.inf
        self.settings_lock = threading.RLock()
        self.cancel = threading.Event()
        self.bandwidth = BandwidthMonitor(ctx)
        self.batch_jitter_factor = 1.0
        self._batch_prepared = False
        self._total_received = 0
        self._recv_lock = threading.Lock()
        self.last_cooldown_reason = 'normal'
        self.last_cooldown_detail = ''
        self.gate = RateGate(self.settings)
        self.connections = 1
        self.active_connections = 0
        self.rate = effective_rate(self.initial)
        self.identifier = None
        self.target_url = None
        self.sockets = set()
        self.socket_lock = threading.Lock()

    def _add_received(self, count):
        with self._recv_lock:
            self._total_received += count

    def _received_total(self):
        with self._recv_lock:
            return self._total_received

    def prepare_batch(self, force=False):
        from .traffic import validate
        with self.settings_lock:
            if self._batch_prepared and not force:
                return self.batch_jitter_factor
            item = validate(configuration(self.ctx)['traffic'])
            if item['rate_jitter']:
                low = item['rate_jitter_min_ratio']
                self.batch_jitter_factor = random.SystemRandom().uniform(low, 1.0)
            else:
                self.batch_jitter_factor = 1.0
            self._batch_prepared = True
            self.checked = -math.inf
            return self.batch_jitter_factor

    def effective_concurrency(self, settings=None):
        settings = settings or self.settings()
        base_rate = settings.get('base_rate', settings['rate'])
        return recommended_concurrency(base_rate, settings['max_concurrency'], settings['adaptive_concurrency'])

    def batch_bytes(self):
        self.prepare_batch()
        settings = self.settings()
        return batch_bytes(settings['rate'], self.effective_concurrency(settings), settings['batch_seconds'])

    def wait_ready(self, directory, progress):
        # Previous failed workers have joined before the coordinator retries or
        # switches source. Their cancellation must not cancel the next batch.
        self.cancel.clear()
        self.checked = -math.inf
        state = cooldown_state(directory)
        until = state['until']
        is_congestion = state['reason'] == 'congestion'
        current_settings = self.settings()
        if not is_congestion and current_settings['cooldown_max_seconds'] == 0:
            until = 0
        if is_congestion and not current_settings['congestion_backoff_enabled']:
            until = 0
        progress.connections = 0
        progress.cooldown_until = until
        progress.cooldown_reason = state['reason'] if until > time.time() else 'normal'
        progress.cooldown_detail = state['detail'] if until > time.time() else ''
        if until > time.time():
            if is_congestion:
                engine.log('疑似限速/拥塞长退避：剩余 {:.1f} 秒（{}）'.format(
                    until - time.time(), state['detail'] or '降低建连频次'))
            else:
                engine.log('任务间隔：随机等待剩余 {:.1f} 秒'.format(until - time.time()))
        while until > time.time():
            self.settings()  # Pause/stop and configuration errors remain responsive while idle.
            progress(0, 0)
            time.sleep(min(0.2, max(0, until - time.time())))
        progress.cooldown_until = 0
        progress.cooldown_reason = 'normal'
        progress.cooldown_detail = ''

    def schedule_cooldown(self, directory, actual_bytes=None, elapsed=None, target_mbps=None,
                          transient_retries=0, failed=False):
        from .traffic import validate
        settings = validate(configuration(self.ctx)['traffic'])
        previous = cooldown_state(directory)
        slow_batches = previous['consecutive_slow_batches']
        retry_count = previous['consecutive_transient_retries'] + max(0, int(transient_retries))
        actual_mbps = None
        if (actual_bytes is not None and elapsed is not None and elapsed > 0
                and target_mbps is not None and target_mbps > 0):
            actual_mbps = actual_bytes * 8.0 / (elapsed * 1e6)
            if elapsed >= 1.0 or actual_bytes >= 64 * 1024:
                if actual_mbps < target_mbps * settings['congestion_speed_ratio']:
                    slow_batches += 1
                else:
                    slow_batches = 0
                    if transient_retries == 0:
                        retry_count = 0
        finished = time.time()
        slow_triggered = (settings['congestion_backoff_enabled']
                          and slow_batches >= settings['congestion_slow_batches'])
        retry_triggered = (settings['congestion_backoff_enabled']
                           and retry_count >= settings['congestion_retry_threshold'])
        if slow_triggered or retry_triggered:
            delay = random.SystemRandom().uniform(
                settings['congestion_cooldown_min_seconds'],
                settings['congestion_cooldown_max_seconds'])
            if slow_triggered:
                detail = '连续 {} 批有效载荷速率低于目标限速 {:.0f}%（最近 {:.2f}/{:.2f} Mbps），疑似云厂商 QoS 限速或源站拥塞，长退避 {:.0f} 秒'.format(
                    slow_batches, settings['congestion_speed_ratio'] * 100,
                    actual_mbps or 0.0, target_mbps or 0.0, delay)
            else:
                detail = '临时网络超时/重试累计达到 {} 次，疑似触发拥塞或限速，长退避 {:.0f} 秒'.format(
                    retry_count, delay)
            record = {
                'finished_at': finished,
                'delay_seconds': delay,
                'until': finished + delay,
                'reason': 'congestion',
                'detail': detail,
                'consecutive_slow_batches': 0,
                'consecutive_transient_retries': 0,
                'triggered_slow_batches': slow_batches,
                'triggered_transient_retries': retry_count,
                'last_effective_mbps': round(actual_mbps, 3) if actual_mbps is not None else previous['last_effective_mbps'],
                'last_target_mbps': round(target_mbps, 3) if target_mbps is not None else previous['last_target_mbps'],
            }
            write_json(directory / 'cooldown.json', record)
            self.last_cooldown_reason = 'congestion'
            self.last_cooldown_detail = detail
            engine.log(detail)
            return 'congestion'
        if failed:
            # Persist transient retry streak without shortening an active cooldown.
            record = {
                'finished_at': previous['finished_at'],
                'delay_seconds': previous['delay_seconds'],
                'until': previous['until'],
                'reason': previous['reason'],
                'detail': previous['detail'],
                'consecutive_slow_batches': slow_batches,
                'consecutive_transient_retries': retry_count,
                'last_effective_mbps': previous['last_effective_mbps'],
                'last_target_mbps': previous['last_target_mbps'],
            }
            write_json(directory / 'cooldown.json', record)
            self.last_cooldown_reason = previous['reason']
            self.last_cooldown_detail = previous['detail']
            return previous['reason']
        delay = random.SystemRandom().uniform(settings['cooldown_min_seconds'], settings['cooldown_max_seconds'])
        record = {
            'finished_at': finished,
            'delay_seconds': delay,
            'until': finished + delay,
            'reason': 'normal',
            'detail': '',
            'consecutive_slow_batches': slow_batches,
            'consecutive_transient_retries': retry_count,
            'last_effective_mbps': round(actual_mbps, 3) if actual_mbps is not None else previous['last_effective_mbps'],
            'last_target_mbps': round(target_mbps, 3) if target_mbps is not None else previous['last_target_mbps'],
        }
        write_json(directory / 'cooldown.json', record)
        self.last_cooldown_reason = 'normal'
        self.last_cooldown_detail = ''
        return 'normal'

    def abort(self):
        self.cancel.set()
        with self.socket_lock:
            for sock in self.sockets:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    def settings(self):
        from .traffic import effective_rate, task_directory, validate
        with self.settings_lock:
            if self.cancel.is_set():
                raise engine.Stop('下载已取消')
            stamp = time.monotonic()
            if self.cached is None or stamp - self.checked >= 0.2:
                item = validate(configuration(self.ctx)['traffic'])
                if any(item[k] != self.initial[k] for k in ('state_dir', 'timezone', 'region')):
                    raise engine.Stop('计量目录、时区或地区已更改，请重新启动下载')
                flags = read_json(task_directory(self.ctx) / 'control.json', {})
                if item['paused'] or flags.get('pause') or self.identifier and flags.get('stop') == self.identifier:
                    raise engine.Stop('下载已暂停或停止')
                if self.target_url and self.target_url not in item['authorized_urls']:
                    raise engine.Stop('下载地址授权已撤销')
                base_rate = effective_rate(item)
                if self.ceiling is not None:
                    base_rate = min(base_rate, self.ceiling)
                jitter = self.batch_jitter_factor if item['rate_jitter'] else 1.0
                rate = base_rate * jitter
                dynamic_cap = self.bandwidth.sample(item, self._received_total())
                if dynamic_cap is not None:
                    rate = min(rate, dynamic_cap)
                self.rate = max(0.01, rate)
                self.cached = dict(item, rate=self.rate, base_rate=base_rate, jitter_factor=jitter,
                                   external_mbps=self.bandwidth.external_mbps,
                                   nic_total_mbps=self.bandwidth.nic_total_mbps)
                self.checked = stamp
            return self.cached

    def _receive(self, network, target, offset, amount, on_chunk, hasher):
        """One bounded range. No worker may write a shared quota/progress file."""
        conn = response = raw = None
        url = engine.download_url(target, amount)
        try:
            for _ in range(5):
                current_settings = self.settings()
                rcvbuf = recommended_rcvbuf(current_settings['rate'])
                conn, parsed, address, country = _connect_network(network, url, self.initial['region'], rcvbuf=rcvbuf)
                if self.initial['region'] == 'cn' and country != 'CN':
                    raise engine.RegionMismatchError(
                        '{} 归属 {}，严格拒绝非中国大陆 IP'.format(address, country),
                        host=parsed.hostname, address=address, country=country)
                conn.request('GET', engine.request_path(parsed), headers={
                    'User-Agent': engine.UA, 'Accept-Encoding': 'identity', 'Connection': 'close',
                    'Range': 'bytes={}-{}'.format(offset, offset + amount - 1)})
                raw = conn.sock
                if raw is not None:
                    with self.socket_lock:
                        self.sockets.add(raw)
                    self.settings()
                response = conn.getresponse()
                if response.status in (301, 302, 303, 307, 308):
                    location = response.getheader('Location')
                    if not location:
                        raise OSError('重定向缺少目标')
                    url = urljoin(url, location)
                    engine.parse_url(url)
                    response.close()
                    conn.close()
                    with self.socket_lock:
                        self.sockets.discard(raw)
                    continue
                if response.status not in (200, 206):
                    raise engine.DownloadHTTPError(response.status, address, country, response.getheader('Retry-After'))
                if 'html' in response.getheader('Content-Type', '').lower():
                    raise OSError('下载端返回网页，可能被限制访问')
                if response.getheader('Content-Encoding', 'identity').lower() != 'identity':
                    raise OSError('不接受压缩传输')
                expected = amount
                if response.status == 206:
                    match = re.fullmatch(r'bytes (\d+)-(\d+)/(\d+)', response.getheader('Content-Range', ''))
                    if not match:
                        raise OSError('Range 响应无效')
                    first, last, total = map(int, match.groups())
                    if first != offset or not 0 <= last < total or last + 1 > offset + amount:
                        raise OSError('Range 响应越界')
                    expected = last - first + 1
                elif target['kind'] == 'range' or offset and target['kind'] != 'generated':
                    raise OSError('资源不支持分段 Range；可改用下行测速模式独立读取')
                elif response.getheader('Content-Length'):
                    expected = min(amount, int(response.getheader('Content-Length')))
                if expected <= 0:
                    raise OSError('下载内容为空')
                actual = 0
                with tempfile.TemporaryFile(prefix='payload-', dir=str(self.ctx.path(self.initial['state_dir']))) as output:
                    while actual < expected:
                        permitted = self.gate.acquire(expected - actual)
                        while permitted > 0 and actual < expected:
                            chunk = response.read1(min(permitted, expected - actual))
                            if not chunk:
                                raise OSError('下载提前中断')
                            # Account before any fallible disk write or cancellation check.
                            actual += len(chunk)
                            self._add_received(len(chunk))
                            on_chunk(len(chunk))
                            if hasher is not None:
                                hasher.update(chunk)
                            output.write(chunk)
                            permitted -= len(chunk)
                if actual != amount:
                    raise OSError('资源长度不足本次分段')
                return address, country
            raise OSError('下载重定向过多')
        finally:
            with self.socket_lock:
                self.sockets.discard(raw)
            if response is not None:
                response.close()
            if conn is not None:
                conn.close()

    def transfer(self, network, direction, item, target, amount, directory, data, path,
                 offset=0, hasher=None, progress=None):
        if direction != 'download':
            raise ValueError('仅支持下行')
        self.cancel.clear()
        self.checked = -math.inf
        if self.legacy:
            self.pending = []  # Legacy chunks measure traffic, not a resumable file.
        self.target_url = target['url']
        self.prepare_batch()
        settings = self.settings()
        self.connections = min(self.effective_concurrency(settings), amount) if hasher is None else 1
        if hasher is not None and self.mode == 'speedtest':
            raise Error('测速数据不支持文件 SHA256 校验，请使用 file 模式')
        # Pending ranges identify holes, rather than assuming received_bytes is a
        # contiguous offset. The unused tail is retained when a budget shrinks.
        if self.pending:
            ranges, tail, left = [], [], amount
            for first, length in self.pending:
                take = min(length, left)
                if take:
                    ranges.append([first, take])
                if take < length:
                    tail.append([first + take, length - take])
                left -= take
            amount -= left
        else:
            ranges, tail = [], []
            each, extra = divmod(amount, self.connections)
            cursor = offset
            for index in range(self.connections):
                length = each + (index < extra)
                ranges.append([cursor, length])
                cursor += length
        received = [0] * len(ranges)
        completed = [False] * len(ranges)
        errors = []
        transient_retries = [0]
        rate_samples = [settings['rate']]
        lock = threading.RLock()
        entry = data['download']
        if progress is None:
            from .progress import reporter
            progress = reporter(directory, data, requested=amount)
        progress.connections = self.connections
        progress.mode = self.mode
        self.wait_ready(directory, progress)
        progress.connections = self.connections
        started = time.monotonic()
        entry['reserved'] = amount
        engine.atomic_json(path, data)
        progress(0, 0)

        def worker(index):
            first, length = ranges[index]
            def add(count):
                with lock:
                    received[index] += count
            with lock:
                self.active_connections += 1
            try:
                for attempt in range(3):
                    try:
                        current = received[index]
                        # Speed tests are independent bounded responses, not file assembly.
                        position = 0 if self.mode == 'speedtest' or target['kind'] == 'generated' else first + current
                        selected = dict(target, kind='file') if self.mode == 'speedtest' and target['kind'] != 'generated' else target
                        address, country = self._receive(network, selected, position, length - current, add, hasher)
                        completed[index] = True
                        return
                    except engine.ERRORS as exc:
                        if received[index] == length:
                            completed[index] = True
                            return
                        is_transient = engine.transient(exc)
                        if is_transient:
                            with lock:
                                transient_retries[0] += 1
                        # The legacy scheduler owns per-source Retry-After and
                        # failover; do not hide those signals inside a worker.
                        if self.legacy or attempt == 2 or not is_transient:
                            raise
                        until = time.monotonic() + max(attempt + 1, getattr(exc, 'retry_after', 0))
                        while time.monotonic() < until:
                            self.settings()
                            time.sleep(min(0.05, max(0, until - time.monotonic())))
            except BaseException as exc:
                with lock:
                    errors.append(exc)
                self.abort()
            finally:
                with lock:
                    self.active_connections -= 1

        pending_indices = iter(range(len(ranges)))
        def run_worker():
            while not self.cancel.is_set():
                with lock:
                    index = next(pending_indices, None)
                if index is None:
                    return
                worker(index)
        threads = [threading.Thread(target=run_worker, daemon=True)
                   for _ in range(min(self.connections, len(ranges)))]
        interrupted = None
        try:
            for thread in threads:
                thread.start()
            while any(thread.is_alive() for thread in threads):
                with lock:
                    actual = sum(received)
                try:
                    live_settings = self.settings()
                    rate_samples.append(live_settings['rate'])
                    progress.effective_rate_mbps = live_settings['rate']
                    progress.external_mbps = live_settings.get('external_mbps', 0.0)
                except engine.Stop:
                    pass
                progress.connections = self.active_connections
                progress(actual, time.monotonic() - started)
                time.sleep(0.05)
        except BaseException as exc:
            interrupted = exc
            self.abort()
        finally:
            # Stop readers and wait for socket timeouts before releasing the quota
            # lock. No worker may continue traffic after its reservation settles.
            for thread in threads:
                if thread.ident is not None:
                    thread.join()
            self._batch_prepared = False
            actual = sum(received)
            self.pending = [[first + received[index], length - received[index]]
                            for index, (first, length) in enumerate(ranges) if received[index] < length] + tail
            entry['bytes'] += actual
            entry['confirmed'] += sum(received[i] for i in range(len(ranges)) if completed[i])
            entry['reserved'] = 0
            elapsed = max(0.000001, time.monotonic() - started)
            if actual:
                entry['observed_bps'] = (entry.get('observed_bps', actual / elapsed) + actual / elapsed) / 2
            engine.atomic_json(path, data)
            progress(actual, elapsed, final=True)
        if interrupted:
            raise interrupted
        if errors:
            if transient_retries[0] > 0:
                self.schedule_cooldown(directory, transient_retries=transient_retries[0], failed=True)
            # Already retried exact unfinished ranges; never restart at sum(bytes).
            substantive = errors[0]
            if isinstance(substantive, engine.Stop):
                raise substantive
            if isinstance(substantive, engine.ERRORS):
                raise TransferError(substantive)
            raise substantive
        avg_target_mbps = sum(rate_samples) / len(rate_samples) if rate_samples else settings['rate']
        self.schedule_cooldown(directory, actual_bytes=actual, elapsed=elapsed,
                               target_mbps=avg_target_mbps, transient_retries=transient_retries[0])
        engine.log('下行 {} 字节，{} 连接，目标速率 {:.2f} Mbps，模式={}，临时内容已清理'.format(
            actual, self.connections, avg_target_mbps, self.mode))
        return actual


def legacy_session():
    from .core import Context
    return Session(Context(), legacy=True)
