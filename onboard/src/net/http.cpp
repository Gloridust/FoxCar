#include "net/http.hpp"

#include <arpa/inet.h>
#include <fcntl.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <poll.h>
#include <sys/socket.h>
#include <unistd.h>

#include <cerrno>
#include <cstring>

#include "common/log.hpp"
#include "common/util.hpp"
#include "net/crypto.hpp"

namespace fc {

namespace {

const char* status_text(int code) {
    switch (code) {
        case 101: return "Switching Protocols";
        case 200: return "OK";
        case 204: return "No Content";
        case 206: return "Partial Content";
        case 302: return "Found";
        case 304: return "Not Modified";
        case 400: return "Bad Request";
        case 403: return "Forbidden";
        case 404: return "Not Found";
        case 405: return "Method Not Allowed";
        case 409: return "Conflict";
        case 411: return "Length Required";
        case 413: return "Payload Too Large";
        case 500: return "Internal Server Error";
        case 501: return "Not Implemented";
        case 503: return "Service Unavailable";
        case 504: return "Gateway Timeout";
        default: return "Status";
    }
}

std::string json_escape(const std::string& s) {
    std::string out;
    for (unsigned char c : s) {
        switch (c) {
            case '"': out += "\\\""; break;
            case '\\': out += "\\\\"; break;
            case '\n': out += "\\n"; break;
            case '\r': out += "\\r"; break;
            case '\t': out += "\\t"; break;
            default:
                if (c < 0x20) {
                    char buf[8];
                    snprintf(buf, sizeof(buf), "\\u%04x", c);
                    out += buf;
                } else {
                    out.push_back(static_cast<char>(c));
                }
        }
    }
    return out;
}

const size_t kMaxHeader = 16 * 1024;
const size_t kMaxBody = 1024 * 1024;
const size_t kMaxWsMessage = 256 * 1024;

}  // namespace

std::string HttpRequest::header(const std::string& key) const {
    auto it = headers.find(to_lower(key));
    return it == headers.end() ? std::string() : it->second;
}

std::string HttpRequest::param(const std::string& key) const {
    auto q = parse_query(query);
    auto it = q.find(key);
    return it == q.end() ? std::string() : it->second;
}

std::string url_decode(const std::string& s, bool plus_as_space) {
    std::string out;
    for (size_t i = 0; i < s.size(); i++) {
        char c = s[i];
        if (c == '%' && i + 2 < s.size() && isxdigit(static_cast<unsigned char>(s[i + 1])) &&
            isxdigit(static_cast<unsigned char>(s[i + 2]))) {
            out.push_back(static_cast<char>(strtol(s.substr(i + 1, 2).c_str(), nullptr, 16)));
            i += 2;
        } else if (c == '+' && plus_as_space) {
            out.push_back(' ');
        } else {
            out.push_back(c);
        }
    }
    return out;
}

std::map<std::string, std::string> parse_query(const std::string& q) {
    std::map<std::string, std::string> out;
    for (const auto& part : split(q, '&')) {
        if (part.empty()) continue;
        auto eq = part.find('=');
        if (eq == std::string::npos)
            out[url_decode(part, true)] = "";
        else
            out[url_decode(part.substr(0, eq), true)] = url_decode(part.substr(eq + 1), true);
    }
    return out;
}

const char* mime_type_for(const std::string& path) {
    std::string p = to_lower(path);
    if (ends_with(p, ".html") || ends_with(p, ".htm")) return "text/html; charset=utf-8";
    if (ends_with(p, ".js") || ends_with(p, ".mjs")) return "text/javascript; charset=utf-8";
    if (ends_with(p, ".css")) return "text/css; charset=utf-8";
    if (ends_with(p, ".json")) return "application/json; charset=utf-8";
    if (ends_with(p, ".webmanifest")) return "application/manifest+json";
    if (ends_with(p, ".svg")) return "image/svg+xml";
    if (ends_with(p, ".png")) return "image/png";
    if (ends_with(p, ".jpg") || ends_with(p, ".jpeg")) return "image/jpeg";
    if (ends_with(p, ".ico")) return "image/x-icon";
    if (ends_with(p, ".txt") || ends_with(p, ".md")) return "text/plain; charset=utf-8";
    if (ends_with(p, ".wasm")) return "application/wasm";
    return "application/octet-stream";
}

// ---------------------------------------------------------------- HttpConn

HttpConn::HttpConn(int fd, std::string remote) : fd_(fd), remote_(std::move(remote)) {
    int one = 1;
    setsockopt(fd_, IPPROTO_TCP, TCP_NODELAY, &one, sizeof(one));
    set_send_timeout_ms(5000);
}

HttpConn::~HttpConn() {
    if (fd_ >= 0) {
        shutdown(fd_, SHUT_RDWR);
        ::close(fd_);
    }
}

void HttpConn::set_send_timeout_ms(int ms) {
    timeval tv{};
    tv.tv_sec = ms / 1000;
    tv.tv_usec = (ms % 1000) * 1000;
    setsockopt(fd_, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof(tv));
}

bool HttpConn::send_all(const void* data, size_t len) {
    const char* p = static_cast<const char*>(data);
    while (len > 0) {
        ssize_t n = ::send(fd_, p, len, MSG_NOSIGNAL);
        if (n < 0) {
            if (errno == EINTR) continue;
            return false;
        }
        p += n;
        len -= static_cast<size_t>(n);
    }
    return true;
}

bool HttpConn::send_head(int status, const std::string& content_type, int64_t content_length,
                         const HttpHeaders& extra) {
    std::string h = "HTTP/1.1 " + std::to_string(status) + " " + status_text(status) + "\r\n";
    if (!content_type.empty()) h += "Content-Type: " + content_type + "\r\n";
    if (content_length >= 0) {
        h += "Content-Length: " + std::to_string(content_length) + "\r\n";
    } else {
        keep_alive = false;
    }
    h += keep_alive ? "Connection: keep-alive\r\n" : "Connection: close\r\n";
    h += "Access-Control-Allow-Origin: *\r\n";
    for (const auto& kv : extra) h += kv.first + ": " + kv.second + "\r\n";
    h += "\r\n";
    return send_str(h);
}

bool HttpConn::send_response(int status, const std::string& content_type, const std::string& body,
                             const HttpHeaders& extra) {
    if (!send_head(status, content_type, static_cast<int64_t>(body.size()), extra)) return false;
    if (head_only || body.empty()) return true;
    return send_str(body);
}

bool HttpConn::send_error(int status, const std::string& message) {
    return send_json(status, "{\"ok\":false,\"error\":\"" + json_escape(message) + "\"}");
}

int HttpConn::read_some(char* buf, size_t n, int timeout_ms) {
    pollfd pfd{fd_, POLLIN, 0};
    for (;;) {
        int r = poll(&pfd, 1, timeout_ms);
        if (r < 0 && errno == EINTR) continue;
        if (r <= 0) return 0;
        break;
    }
    for (;;) {
        ssize_t got = recv(fd_, buf, n, 0);
        if (got < 0 && errno == EINTR) continue;
        if (got < 0) return -1;
        return static_cast<int>(got);
    }
}

// ---------------------------------------------------------------- WsConn

bool WsConn::send_frame(int opcode, const std::string& payload) {
    std::lock_guard<std::mutex> lock(write_mu_);
    if (closed_) return false;
    std::string hdr;
    hdr.push_back(static_cast<char>(0x80 | (opcode & 0x0f)));
    size_t n = payload.size();
    if (n < 126) {
        hdr.push_back(static_cast<char>(n));
    } else if (n < 65536) {
        hdr.push_back(126);
        hdr.push_back(static_cast<char>((n >> 8) & 0xff));
        hdr.push_back(static_cast<char>(n & 0xff));
    } else {
        hdr.push_back(127);
        for (int i = 7; i >= 0; i--) hdr.push_back(static_cast<char>((static_cast<uint64_t>(n) >> (i * 8)) & 0xff));
    }
    // 两段一起发，避免小包
    std::string frame = hdr + payload;
    const char* p = frame.data();
    size_t len = frame.size();
    while (len > 0) {
        ssize_t w = ::send(fd_, p, len, MSG_NOSIGNAL);
        if (w < 0) {
            if (errno == EINTR) continue;
            closed_ = true;
            shutdown(fd_, SHUT_RDWR);  // 唤醒读线程，让它清理
            return false;
        }
        p += w;
        len -= static_cast<size_t>(w);
    }
    return true;
}

bool WsConn::send_text(const std::string& text) { return send_frame(0x1, text); }

void WsConn::close() {
    send_frame(0x8, std::string("\x03\xe8", 2));  // 1000 正常关闭
    std::lock_guard<std::mutex> lock(write_mu_);
    if (!closed_) {
        closed_ = true;
        shutdown(fd_, SHUT_RDWR);
    }
}

void WsConn::mark_closed() {
    std::lock_guard<std::mutex> lock(write_mu_);
    closed_ = true;
}

// ---------------------------------------------------------------- HttpServer

HttpServer::HttpServer() = default;

HttpServer::~HttpServer() { stop(); }

void HttpServer::route(const std::string& method, const std::string& path, Handler h) {
    routes_.push_back({method, path, false, std::move(h)});
}

void HttpServer::route_prefix(const std::string& method, const std::string& prefix, Handler h) {
    routes_.push_back({method, prefix, true, std::move(h)});
}

void HttpServer::websocket(const std::string& path, WsHandlers handlers) { ws_routes_[path] = std::move(handlers); }

bool HttpServer::listen(int port, std::string* err) {
    int fd = socket(AF_INET, SOCK_STREAM | SOCK_CLOEXEC, 0);
    if (fd < 0) {
        if (err) *err = std::string("socket: ") + strerror(errno);
        return false;
    }
    int one = 1;
    setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &one, sizeof(one));
    sockaddr_in addr{};
    addr.sin_family = AF_INET;
    addr.sin_addr.s_addr = htonl(INADDR_ANY);
    addr.sin_port = htons(static_cast<uint16_t>(port));
    if (bind(fd, reinterpret_cast<sockaddr*>(&addr), sizeof(addr)) != 0 || ::listen(fd, 16) != 0) {
        if (err) *err = "端口 " + std::to_string(port) + ": " + strerror(errno);
        ::close(fd);
        return false;
    }
    socklen_t len = sizeof(addr);
    getsockname(fd, reinterpret_cast<sockaddr*>(&addr), &len);
    listen_fds_.push_back(fd);
    ports_.push_back(ntohs(addr.sin_port));
    return true;
}

int HttpServer::bound_port(size_t index) const { return index < ports_.size() ? ports_[index] : -1; }

void HttpServer::start() {
    running_ = true;
    for (int fd : listen_fds_) spawn_thread([this, fd] { accept_loop(fd); }, 128 * 1024, "http-accept");
}

void HttpServer::stop() {
    if (!running_.exchange(false)) return;
    for (int fd : listen_fds_) {
        shutdown(fd, SHUT_RDWR);
        ::close(fd);
    }
    listen_fds_.clear();
    for (auto& ws : ws_clients()) ws->close();
}

void HttpServer::accept_loop(int listen_fd) {
    while (running_) {
        sockaddr_in addr{};
        socklen_t len = sizeof(addr);
        int fd = accept4(listen_fd, reinterpret_cast<sockaddr*>(&addr), &len, SOCK_CLOEXEC);
        if (fd < 0) {
            if (errno == EINTR) continue;
            if (!running_) break;
            usleep(100 * 1000);
            continue;
        }
        char ip[INET_ADDRSTRLEN] = "?";
        inet_ntop(AF_INET, &addr.sin_addr, ip, sizeof(ip));
        std::string remote = std::string(ip) + ":" + std::to_string(ntohs(addr.sin_port));
        if (active_conns_.load() >= max_conns_) {
            static const char busy[] =
                "HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\nConnection: close\r\n\r\n";
            ::send(fd, busy, sizeof(busy) - 1, MSG_NOSIGNAL);
            ::close(fd);
            continue;
        }
        active_conns_++;
        if (!spawn_thread([this, fd, remote] { handle_connection(fd, remote); }, 192 * 1024, "http-conn")) {
            active_conns_--;
            ::close(fd);
        }
    }
}

void HttpServer::handle_connection(int fd, std::string remote) {
    {
        HttpConn conn(fd, remote);
        sockaddr_in local{};
        socklen_t len = sizeof(local);
        char lip[INET_ADDRSTRLEN] = "";
        if (getsockname(fd, reinterpret_cast<sockaddr*>(&local), &len) == 0)
            inet_ntop(AF_INET, &local.sin_addr, lip, sizeof(lip));
        int timeout = 10000;
        while (running_) {
            HttpRequest req;
            req.remote = remote;
            req.local_ip = lip;
            int r = read_request(conn, req, timeout);
            if (r == 0) break;
            if (r < 0) {
                conn.keep_alive = false;
                conn.send_error(r == -2 ? 413 : 400, r == -2 ? "请求太大" : "请求格式错误");
                break;
            }
            std::string connection = to_lower(req.header("connection"));
            conn.keep_alive = req.version == "HTTP/1.1" ? connection.find("close") == std::string::npos
                                                        : connection.find("keep-alive") != std::string::npos;
            conn.head_only = req.method == "HEAD";
            conn.took_over = false;
            dispatch(req, conn);
            if (conn.took_over || !conn.keep_alive) break;
            timeout = 5000;  // 长连接空闲超时
        }
    }
    active_conns_--;
}

// 返回 1 成功，0 连接关闭或超时，-1 格式错误，-2 太大
int HttpServer::read_request(HttpConn& conn, HttpRequest& req, int first_timeout_ms) {
    std::string& buf = conn.pending;
    size_t hdr_end;
    char tmp[4096];
    while ((hdr_end = buf.find("\r\n\r\n")) == std::string::npos) {
        if (buf.size() > kMaxHeader) return -2;
        int n = conn.read_some(tmp, sizeof(tmp), buf.empty() ? first_timeout_ms : 10000);
        if (n <= 0) return buf.empty() ? 0 : -1;
        buf.append(tmp, static_cast<size_t>(n));
    }
    std::string head = buf.substr(0, hdr_end);
    auto lines = split(head, '\n');
    if (lines.empty()) return -1;
    auto parts = split(trim(lines[0]), ' ');
    if (parts.size() != 3) return -1;
    req.method = parts[0];
    req.target = parts[1];
    req.version = parts[2];
    auto qpos = req.target.find('?');
    req.path = url_decode(req.target.substr(0, qpos));
    if (qpos != std::string::npos) req.query = req.target.substr(qpos + 1);
    for (size_t i = 1; i < lines.size(); i++) {
        std::string line = trim(lines[i]);
        auto colon = line.find(':');
        if (colon == std::string::npos) continue;
        req.headers[to_lower(trim(line.substr(0, colon)))] = trim(line.substr(colon + 1));
    }
    size_t body_len = 0;
    std::string cl = req.header("content-length");
    if (!cl.empty()) {
        char* end = nullptr;
        unsigned long long v = strtoull(cl.c_str(), &end, 10);
        if (!end || *end) return -1;
        if (v > kMaxBody) return -2;
        body_len = static_cast<size_t>(v);
    } else if (!req.header("transfer-encoding").empty()) {
        return -1;  // 不支持分块请求体
    }
    size_t need = hdr_end + 4 + body_len;
    while (buf.size() < need) {
        int n = conn.read_some(tmp, sizeof(tmp), 10000);
        if (n <= 0) return -1;
        buf.append(tmp, static_cast<size_t>(n));
    }
    req.body = buf.substr(hdr_end + 4, body_len);
    buf.erase(0, need);
    return 1;
}

bool HttpServer::host_is_local(const std::string& host_header) const {
    std::string host = to_lower(host_header);
    if (host.empty()) return true;
    if (host[0] == '[') return true;  // IPv6 字面量
    auto colon = host.rfind(':');
    if (colon != std::string::npos) host = host.substr(0, colon);
    in_addr tmp{};
    if (inet_pton(AF_INET, host.c_str(), &tmp) == 1) return true;
    if (host == "localhost" || ends_with(host, ".local") || ends_with(host, ".lan") || host.find('.') == std::string::npos)
        return true;
    return false;
}

void HttpServer::dispatch(HttpRequest& req, HttpConn& conn) {
    if (req.method == "OPTIONS") {
        conn.send_response(204, "", "",
                           {{"Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS"},
                            {"Access-Control-Allow-Headers", "Content-Type"},
                            {"Access-Control-Max-Age", "600"}});
        return;
    }
    auto ws = ws_routes_.find(req.path);
    if (ws != ws_routes_.end() && to_lower(req.header("upgrade")) == "websocket") {
        serve_websocket(req, conn, ws->second);
        return;
    }
    if (captive_portal_ && (req.method == "GET" || req.method == "HEAD") && !host_is_local(req.header("host"))) {
        std::string target = "http://" + (req.local_ip.empty() ? std::string("192.168.4.1") : req.local_ip) + "/";
        conn.send_response(302, "text/html; charset=utf-8",
                           "<html><body><a href=\"" + target + "\">FoxCar</a></body></html>",
                           {{"Location", target}, {"Cache-Control", "no-store"}});
        return;
    }
    std::string method = req.method == "HEAD" ? "GET" : req.method;
    for (const auto& r : routes_) {
        if (r.prefix || r.method != method || r.path != req.path) continue;
        r.handler(req, conn);
        return;
    }
    for (const auto& r : routes_) {
        if (!r.prefix || r.method != method || !starts_with(req.path, r.path)) continue;
        r.handler(req, conn);
        return;
    }
    if (method == "GET") {
        serve_static(req, conn);
        return;
    }
    bool path_known = false;
    for (const auto& r : routes_)
        if (r.prefix ? starts_with(req.path, r.path) : r.path == req.path) path_known = true;
    conn.send_error(path_known ? 405 : 404, path_known ? "不支持的请求方法" : "没有这个接口");
}

void HttpServer::serve_static(const HttpRequest& req, HttpConn& conn) {
    std::string path = req.path;
    if (path.empty() || path[0] != '/' || path.find("..") != std::string::npos) {
        conn.send_error(400, "非法路径");
        return;
    }
    if (path.back() == '/') path += "index.html";
    std::string full = static_root_ + path;
    std::string data;
    if (static_root_.empty() || is_dir(full) || !read_file(full, data)) {
        if (path == "/index.html" && !fallback_page_.empty()) {
            conn.send_response(200, "text/html; charset=utf-8", fallback_page_, {{"Cache-Control", "no-cache"}});
            return;
        }
        conn.send_error(404, "找不到文件 " + path);
        return;
    }
    HttpHeaders extra;
    extra.push_back({"Cache-Control", ends_with(path, ".html") ? "no-cache" : "max-age=300"});
    conn.send_response(200, mime_type_for(path), data, extra);
}

void HttpServer::serve_websocket(const HttpRequest& req, HttpConn& conn, const WsHandlers& h) {
    std::string key = req.header("sec-websocket-key");
    if (key.empty() || req.method != "GET") {
        conn.keep_alive = false;
        conn.send_error(400, "WebSocket 握手缺少 Sec-WebSocket-Key");
        return;
    }
    conn.took_over = true;
    std::string resp =
        "HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
        "Sec-WebSocket-Accept: " +
        websocket_accept_key(key) + "\r\n\r\n";
    if (!conn.send_str(resp)) return;
    conn.set_send_timeout_ms(1500);  // 慢客户端不要拖住遥测广播

    auto ws = std::make_shared<WsConn>(conn.fd(), conn.remote(), next_ws_id_++);
    {
        std::lock_guard<std::mutex> lock(ws_mu_);
        ws_conns_.insert(ws);
    }
    if (h.on_open) h.on_open(ws);

    std::string& buf = conn.pending;
    std::string message;
    int message_opcode = 0;
    char tmp[4096];
    auto need = [&](size_t n) -> bool {
        while (buf.size() < n) {
            int got = conn.read_some(tmp, sizeof(tmp), 60000);  // 60 秒没有任何数据视为断开
            if (got <= 0) return false;
            buf.append(tmp, static_cast<size_t>(got));
        }
        return true;
    };
    while (running_ && ws->alive()) {
        if (!need(2)) break;
        uint8_t b0 = static_cast<uint8_t>(buf[0]), b1 = static_cast<uint8_t>(buf[1]);
        bool fin = b0 & 0x80;
        int opcode = b0 & 0x0f;
        bool masked = b1 & 0x80;
        uint64_t len = b1 & 0x7f;
        size_t pos = 2;
        if (len == 126) {
            if (!need(4)) break;
            len = (uint64_t(uint8_t(buf[2])) << 8) | uint8_t(buf[3]);
            pos = 4;
        } else if (len == 127) {
            if (!need(10)) break;
            len = 0;
            for (int i = 0; i < 8; i++) len = (len << 8) | uint8_t(buf[2 + i]);
            pos = 10;
        }
        if (len > kMaxWsMessage) break;
        uint8_t mask[4] = {0, 0, 0, 0};
        if (masked) {
            if (!need(pos + 4)) break;
            for (int i = 0; i < 4; i++) mask[i] = static_cast<uint8_t>(buf[pos + i]);
            pos += 4;
        }
        if (!need(pos + len)) break;
        std::string payload = buf.substr(pos, static_cast<size_t>(len));
        buf.erase(0, pos + static_cast<size_t>(len));
        if (masked)
            for (size_t i = 0; i < payload.size(); i++) payload[i] = static_cast<char>(payload[i] ^ mask[i & 3]);

        if (opcode == 0x8) {  // close
            ws->send_frame(0x8, payload.substr(0, 2));
            break;
        } else if (opcode == 0x9) {  // ping
            ws->send_frame(0xA, payload);
        } else if (opcode == 0xA) {  // pong
        } else if (opcode == 0x1 || opcode == 0x2 || opcode == 0x0) {
            if (opcode != 0x0) {
                message.clear();
                message_opcode = opcode;
            }
            message += payload;
            if (message.size() > kMaxWsMessage) break;
            if (fin) {
                if (message_opcode == 0x1 && h.on_message) h.on_message(ws, message);
                message.clear();
            }
        } else {
            break;  // 未知操作码
        }
    }
    ws->mark_closed();
    {
        std::lock_guard<std::mutex> lock(ws_mu_);
        ws_conns_.erase(ws);
    }
    if (h.on_close) h.on_close(ws);
}

void HttpServer::broadcast(const std::string& text) {
    for (auto& ws : ws_clients()) ws->send_text(text);
}

size_t HttpServer::ws_count() const {
    std::lock_guard<std::mutex> lock(ws_mu_);
    return ws_conns_.size();
}

std::vector<std::shared_ptr<WsConn>> HttpServer::ws_clients() const {
    std::lock_guard<std::mutex> lock(ws_mu_);
    return std::vector<std::shared_ptr<WsConn>>(ws_conns_.begin(), ws_conns_.end());
}

}  // namespace fc
