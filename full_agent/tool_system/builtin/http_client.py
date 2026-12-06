"""小型同步 HTTP 传输：检查公网地址、固定解析结果、逐跳校验和有界读取。"""

from dataclasses import dataclass
import http.client
import ipaddress
import socket
import ssl
from time import monotonic
from urllib.parse import quote, urljoin, urlsplit

from ..errors import ToolFailure


@dataclass(frozen=True)
class HttpResponse:
    url: str
    status: int
    headers: dict[str, str]
    body: bytes
    truncated: bool


class HttpClient:
    def request(self, method: str, url: str, *, body: bytes | None = None,
                headers: dict[str, str] | None = None, max_bytes: int = 131072,
                timeout_seconds: float = 10) -> HttpResponse:
        deadline = monotonic() + timeout_seconds
        try:
            for _ in range(6):
                parsed, host, port, addresses = self._resolve(url)
                connection = self._connect(parsed.scheme, host, port, addresses, deadline)
                response = None
                try:
                    path = quote(parsed.path or "/", safe="/%:@!$&'()*+,;=-._~")
                    if parsed.query:
                        path += "?" + quote(parsed.query, safe="/%?:@!$&'()*+,;=-._~")
                    request_headers = {"User-Agent": "AgentStudy/1.0", "Accept-Encoding": "identity"}
                    request_headers.update(headers or {})
                    network_socket = connection.sock
                    connection.request(method, path, body=body, headers=request_headers)
                    response = connection.getresponse()
                    if response.status in {301, 302, 303, 307, 308}:
                        # 含 Authorization 的搜索 POST 不跟随重定向，避免凭据转发。
                        if method != "GET" or headers:
                            raise ToolFailure("HTTP_REDIRECT_DENIED", "带请求体或自定义头的请求不跟随重定向")
                        location = response.getheader("Location")
                        if not location:
                            raise ToolFailure("HTTP_ERROR", "重定向缺少目标地址")
                        url = urljoin(url, location)
                        continue
                    if response.getheader("Content-Encoding", "identity").lower() != "identity":
                        raise ToolFailure("UNSUPPORTED_ENCODING", "暂不支持压缩的 HTTP 响应")
                    chunks = bytearray()
                    while len(chunks) <= max_bytes:
                        remaining = deadline - monotonic()
                        if remaining <= 0:
                            raise TimeoutError
                        network_socket.settimeout(remaining)
                        chunk = response.read1(min(8192, max_bytes + 1 - len(chunks)))
                        if not chunk:
                            break
                        chunks.extend(chunk)
                    return HttpResponse(
                        url=url, status=response.status,
                        headers={name.lower(): value for name, value in response.getheaders()},
                        body=bytes(chunks[:max_bytes]), truncated=len(chunks) > max_bytes,
                    )
                finally:
                    if response is not None:
                        response.close()
                    connection.close()
            raise ToolFailure("TOO_MANY_REDIRECTS", "网页重定向次数超过限制")
        except TimeoutError as error:
            raise ToolFailure("HTTP_TIMEOUT", "HTTP 请求超时；未自动重试", retryable=True) from error
        except (OSError, http.client.HTTPException, UnicodeError) as error:
            raise ToolFailure("HTTP_ERROR", "HTTP 请求失败，请检查网络或目标服务", retryable=True) from error

    def _resolve(self, url: str):
        if len(url) > 4096 or any(ord(char) <= 32 or ord(char) == 127 for char in url):
            raise ToolFailure("INVALID_URL", "URL 过长或包含空白/控制字符")
        try:
            parsed = urlsplit(url)
            if parsed.scheme not in {"http", "https"} or not parsed.hostname:
                raise ValueError
            if parsed.username is not None or parsed.password is not None or "%" in parsed.hostname:
                raise ValueError
            host = parsed.hostname.encode("idna").decode("ascii")
            port = parsed.port if parsed.port is not None else (443 if parsed.scheme == "https" else 80)
            if not 1 <= port <= 65535:
                raise ValueError
        except (ValueError, UnicodeError) as error:
            raise ToolFailure("INVALID_URL", "只接受不含账号密码的有效 HTTP(S) URL") from error
        addresses = []
        for address in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM):
            ip = ipaddress.ip_address(address[4][0])
            checked_ip = ip.ipv4_mapped if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped else ip
            if not checked_ip.is_global or checked_ip.is_multicast or checked_ip.is_reserved:
                raise ToolFailure("URL_NOT_ALLOWED", "不允许访问本机、内网或其他非公网地址")
            if str(ip) not in addresses:
                addresses.append(str(ip))
        if not addresses:
            raise ToolFailure("HTTP_ERROR", "目标域名没有可用地址")
        return parsed, host, port, addresses

    def _connect(self, scheme: str, host: str, port: int,
                 addresses: list[str], deadline: float) -> http.client.HTTPConnection:
        last_error = None
        for address in addresses:
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise TimeoutError
            # 连接已检查的 IP，不再次解析域名；TLS 仍校验原始域名并发送 SNI。
            connection_type = http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
            connection = connection_type(host, port, timeout=remaining)
            network_socket = None
            try:
                network_socket = socket.create_connection((address, port), timeout=remaining)
                if scheme == "https":
                    context = ssl.create_default_context()
                    context.set_alpn_protocols(["http/1.1"])
                    network_socket = context.wrap_socket(network_socket, server_hostname=host)
                connection.sock = network_socket
                return connection
            except OSError as error:
                if network_socket is not None:
                    network_socket.close()
                connection.close()
                last_error = error
        raise last_error or OSError("No reachable address")
