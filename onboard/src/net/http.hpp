// 极简 HTTP/1.1 + WebSocket 服务器。每个连接一个线程（栈很小），连接数有上限。
// 只服务局域网里的少量客户端（手机网页、PC 工具），不追求高并发。
#pragma once

#include <atomic>
#include <functional>
#include <map>
#include <memory>
#include <mutex>
#include <set>
#include <string>
#include <utility>
#include <vector>

namespace fc {

using HttpHeaders = std::vector<std::pair<std::string, std::string>>;

struct HttpRequest {
    std::string method, target, path, query, version, body, remote;
    std::string local_ip;                        // 客户端连到的本机地址（热点模式下是 192.168.4.1）
    std::map<std::string, std::string> headers;  // 键为小写
    std::string header(const std::string& key) const;
    std::string param(const std::string& key) const;  // 查询参数
};

std::string url_decode(const std::string& s, bool plus_as_space = false);
std::map<std::string, std::string> parse_query(const std::string& q);
const char* mime_type_for(const std::string& path);

// 一个 HTTP 连接。处理函数通过它写响应；流式接口（MJPEG、tar 下载）也直接用它。
class HttpConn {
public:
    HttpConn(int fd, std::string remote);
    ~HttpConn();
    HttpConn(const HttpConn&) = delete;
    HttpConn& operator=(const HttpConn&) = delete;

    int fd() const { return fd_; }
    const std::string& remote() const { return remote_; }
    bool send_all(const void* data, size_t len);
    bool send_str(const std::string& s) { return send_all(s.data(), s.size()); }
    // content_length < 0 表示不写 Content-Length（流式响应，写完即关闭连接）
    bool send_head(int status, const std::string& content_type, int64_t content_length, const HttpHeaders& extra = {});
    bool send_response(int status, const std::string& content_type, const std::string& body,
                       const HttpHeaders& extra = {});
    bool send_json(int status, const std::string& json_text) {
        return send_response(status, "application/json; charset=utf-8", json_text);
    }
    bool send_error(int status, const std::string& message);
    // 读数据，超时或对端关闭返回 0，出错返回 -1
    int read_some(char* buf, size_t n, int timeout_ms);
    void set_send_timeout_ms(int ms);

    bool keep_alive = false;   // 本次响应后是否保持连接
    bool head_only = false;    // HEAD 请求
    bool took_over = false;    // 处理函数接管了连接（流式输出），返回后直接关闭
    std::string pending;       // 已读入但尚未处理的字节

private:
    int fd_;
    std::string remote_;
};

// WebSocket 连接。send_text 线程安全，可在任意线程调用。
class WsConn {
public:
    WsConn(int fd, std::string remote, int id) : fd_(fd), remote_(std::move(remote)), id_(id) {}
    bool send_text(const std::string& text);
    bool send_frame(int opcode, const std::string& payload);
    void close();
    bool alive() const { return !closed_.load(); }
    int id() const { return id_; }
    const std::string& remote() const { return remote_; }

    // 由应用层使用的会话信息
    std::string client = "unknown";

private:
    friend class HttpServer;
    void mark_closed();
    int fd_;
    std::string remote_;
    int id_;
    std::mutex write_mu_;
    std::atomic<bool> closed_{false};
};

class HttpServer {
public:
    using Handler = std::function<void(const HttpRequest&, HttpConn&)>;
    struct WsHandlers {
        std::function<void(const std::shared_ptr<WsConn>&)> on_open;
        std::function<void(const std::shared_ptr<WsConn>&, const std::string&)> on_message;
        std::function<void(const std::shared_ptr<WsConn>&)> on_close;
    };

    HttpServer();
    ~HttpServer();

    void route(const std::string& method, const std::string& path, Handler h);
    void route_prefix(const std::string& method, const std::string& prefix, Handler h);
    void websocket(const std::string& path, WsHandlers handlers);
    void set_static_root(const std::string& dir) { static_root_ = dir; }
    void set_fallback_page(const std::string& html) { fallback_page_ = html; }
    // 强制门户：Host 不是本机地址时 302 跳到首页，让手机连上热点后自动弹出页面
    void set_captive_portal(bool on) { captive_portal_ = on; }
    void set_max_connections(int n) { max_conns_ = n; }

    bool listen(int port, std::string* err);  // 可多次调用，同时监听多个端口
    int bound_port(size_t index = 0) const;
    void start();
    void stop();

    void broadcast(const std::string& text);
    size_t ws_count() const;
    std::vector<std::shared_ptr<WsConn>> ws_clients() const;

private:
    struct Route {
        std::string method, path;
        bool prefix;
        Handler handler;
    };
    void accept_loop(int listen_fd);
    void handle_connection(int fd, std::string remote);
    int read_request(HttpConn& conn, HttpRequest& req, int first_timeout_ms);
    void dispatch(HttpRequest& req, HttpConn& conn);
    void serve_static(const HttpRequest& req, HttpConn& conn);
    void serve_websocket(const HttpRequest& req, HttpConn& conn, const WsHandlers& h);
    bool host_is_local(const std::string& host) const;

    std::vector<Route> routes_;
    std::map<std::string, WsHandlers> ws_routes_;
    std::string static_root_, fallback_page_;
    bool captive_portal_ = false;
    int max_conns_ = 24;
    std::vector<int> listen_fds_;
    std::vector<int> ports_;
    std::atomic<bool> running_{false};
    std::atomic<int> active_conns_{0};
    std::atomic<int> next_ws_id_{1};
    mutable std::mutex ws_mu_;
    std::set<std::shared_ptr<WsConn>> ws_conns_;
};

}  // namespace fc
