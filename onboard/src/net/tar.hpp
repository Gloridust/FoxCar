// 把录制会话目录打包成 tar 流（ustar 格式，不压缩），边读边发，不占内存。
#pragma once

#include <cstdint>
#include <functional>
#include <string>
#include <vector>

namespace fc {

struct TarEntry {
    std::string name;     // tar 内路径，例如 2026-12-20_001/frames/000000001.jpg
    std::string fs_path;  // 磁盘路径
    int64_t size = 0;
    int64_t mtime = 0;
    bool is_dir = false;
};

// 递归收集 dir 下的文件，tar 内路径以 prefix 开头
std::vector<TarEntry> tar_collect(const std::string& dir, const std::string& prefix);
// 整个 tar 流的字节数，可以写进 Content-Length
int64_t tar_stream_size(const std::vector<TarEntry>& entries);
// 生成 512 字节的头；名字太长时返回 false
bool tar_header(const TarEntry& e, char block[512]);
// 写出整个 tar 流；out 返回 false 时中止
bool tar_write(const std::vector<TarEntry>& entries, const std::function<bool(const char*, size_t)>& out);

}  // namespace fc
