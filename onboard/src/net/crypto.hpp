// WebSocket 握手用到的 SHA-1 与 Base64。
#pragma once

#include <string>

namespace fc {

std::string sha1_raw(const std::string& data);  // 20 字节二进制摘要
std::string sha1_hex(const std::string& data);
std::string base64_encode(const std::string& data);
// Sec-WebSocket-Accept = base64(sha1(key + 固定 GUID))
std::string websocket_accept_key(const std::string& client_key);

}  // namespace fc
