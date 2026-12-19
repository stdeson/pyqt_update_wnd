import time

import requests


_NO_PROXIES = {"http": None, "https": None}


def download_bytes(
    urls,
    timeout=(5, 20),
    retries=2,
    session=None,
    chunk_cb=None,
):
    """按线路顺序 + 重试下载字节流（HTTPS 默认开启证书校验）。

    主线路（如 HTTPS）在网络/证书异常时自动切备线路（由调用方随后做 Ed25519/SHA-256 验签校验）。
    """
    if isinstance(urls, str):
        url_list = [urls]
    else:
        url_list = [u for u in (urls or []) if u]
    if not url_list:
        raise ValueError("下载地址为空")

    own_session = session is None
    sess = session or requests.Session()
    last_err = None
    try:
        for url in url_list:
            for attempt in range(max(1, retries)):
                try:
                    verify_tls = url.lower().startswith("https://")
                    with sess.get(
                        url,
                        stream=True,
                        verify=verify_tls,
                        proxies=_NO_PROXIES,
                        timeout=timeout,
                    ) as resp:
                        resp.raise_for_status()
                        buf = bytearray()
                        for chunk in resp.iter_content(chunk_size=65536):
                            if chunk:
                                buf.extend(chunk)
                                if chunk_cb is not None:
                                    chunk_cb(len(chunk))
                        return bytes(buf)
                except Exception as e:
                    last_err = e
                    if attempt + 1 < retries:
                        time.sleep(0.5 * (attempt + 1))
        raise RuntimeError(f"全部下载线路失败: {last_err}") from last_err
    finally:
        if own_session:
            sess.close()


def download_file(url, save_path, callback_func=None, timeout=(10, 15)):
    start_time = time.time()
    print("开始下载:", url)
    verify_tls = str(url).lower().startswith("https://")
    r = requests.get(
        url,
        stream=True,
        verify=verify_tls,
        proxies=_NO_PROXIES,
        timeout=timeout,
    )
    r.raise_for_status()
    last_cb_ts = 0.0
    with open(save_path, "wb") as f:
        total_length_header = r.headers.get("content-length")
        total_length = int(total_length_header) if total_length_header else 0
        for chunk in r.iter_content(chunk_size=64 * 1024):
            if chunk:
                f.write(chunk)
                now = time.time()
                if callback_func and (now - last_cb_ts >= 0.1 or (total_length and f.tell() >= total_length)):
                    last_cb_ts = now
                    progress_percent = int(f.tell() * 100 / total_length) if total_length > 0 else 0
                    downloaded_size = f.tell() / 1024 / 1024
                    file_size_mb = total_length / 1024 / 1024 if total_length > 0 else 0
                    elapsed = max(now - start_time, 0.001)
                    download_rate_mb = downloaded_size / elapsed
                    if total_length > 0 and download_rate_mb > 0:
                        left_seconds = int((file_size_mb - downloaded_size) / download_rate_mb)
                    else:
                        left_seconds = 0
                    callback_func(
                        round(progress_percent, 2),
                        round(downloaded_size, 2),
                        round(file_size_mb, 2),
                        round(download_rate_mb, 2),
                        left_seconds,
                    )
        f.flush()
    return True
