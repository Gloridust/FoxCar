#include "net/tar.hpp"

#include <sys/stat.h>

#include <algorithm>
#include <cstdio>
#include <cstring>

#include "common/util.hpp"

namespace fc {

namespace {

void collect(const std::string& dir, const std::string& prefix, std::vector<TarEntry>& out) {
    struct stat st {};
    if (stat(dir.c_str(), &st) != 0) return;
    out.push_back({prefix + "/", dir, 0, static_cast<int64_t>(st.st_mtime), true});
    for (const auto& name : list_dir(dir)) {
        std::string path = dir + "/" + name;
        if (stat(path.c_str(), &st) != 0) continue;
        if (S_ISDIR(st.st_mode)) {
            collect(path, prefix + "/" + name, out);
        } else if (S_ISREG(st.st_mode)) {
            if (ends_with(name, ".tmp")) continue;
            out.push_back({prefix + "/" + name, path, static_cast<int64_t>(st.st_size),
                           static_cast<int64_t>(st.st_mtime), false});
        }
    }
}

void put_octal(char* dst, size_t width, uint64_t value) {
    // width 包含结尾的 NUL
    snprintf(dst, width, "%0*llo", static_cast<int>(width - 1), static_cast<unsigned long long>(value));
}

int64_t padded(int64_t size) { return (size + 511) / 512 * 512; }

}  // namespace

std::vector<TarEntry> tar_collect(const std::string& dir, const std::string& prefix) {
    std::vector<TarEntry> out;
    collect(dir, prefix, out);
    return out;
}

int64_t tar_stream_size(const std::vector<TarEntry>& entries) {
    int64_t total = 0;
    for (const auto& e : entries) total += 512 + (e.is_dir ? 0 : padded(e.size));
    return total + 1024;
}

bool tar_header(const TarEntry& e, char block[512]) {
    memset(block, 0, 512);
    std::string name = e.name, prefix;
    if (name.size() > 99) {
        // 在 155 字节以内找一个 '/' 把路径拆成 prefix + name
        size_t cut = name.rfind('/', std::min<size_t>(name.size() - 1, 155));
        if (cut == std::string::npos || name.size() - cut - 1 > 99 || cut > 155) return false;
        prefix = name.substr(0, cut);
        name = name.substr(cut + 1);
    }
    memcpy(block, name.data(), name.size());
    put_octal(block + 100, 8, e.is_dir ? 0755 : 0644);
    put_octal(block + 108, 8, 0);
    put_octal(block + 116, 8, 0);
    put_octal(block + 124, 12, e.is_dir ? 0 : static_cast<uint64_t>(e.size));
    put_octal(block + 136, 12, static_cast<uint64_t>(e.mtime));
    memset(block + 148, ' ', 8);
    block[156] = e.is_dir ? '5' : '0';
    memcpy(block + 257, "ustar", 6);
    memcpy(block + 263, "00", 2);
    memcpy(block + 265, "root", 4);
    memcpy(block + 297, "root", 4);
    if (!prefix.empty()) memcpy(block + 345, prefix.data(), prefix.size());
    unsigned sum = 0;
    for (int i = 0; i < 512; i++) sum += static_cast<unsigned char>(block[i]);
    snprintf(block + 148, 8, "%06o", sum);
    block[155] = ' ';
    return true;
}

bool tar_write(const std::vector<TarEntry>& entries, const std::function<bool(const char*, size_t)>& out) {
    static const char zeros[1024] = {0};
    std::vector<char> buf(64 * 1024);
    for (const auto& e : entries) {
        char hdr[512];
        if (!tar_header(e, hdr)) continue;
        if (!out(hdr, 512)) return false;
        if (e.is_dir) continue;
        FILE* f = fopen(e.fs_path.c_str(), "rb");
        int64_t left = e.size;
        while (left > 0) {
            size_t want = static_cast<size_t>(std::min<int64_t>(left, static_cast<int64_t>(buf.size())));
            size_t got = f ? fread(buf.data(), 1, want, f) : 0;
            if (got < want) memset(buf.data() + got, 0, want - got);  // 文件变短了就补零，保证长度与头一致
            if (!out(buf.data(), want)) {
                if (f) fclose(f);
                return false;
            }
            left -= static_cast<int64_t>(want);
        }
        if (f) fclose(f);
        int64_t pad = padded(e.size) - e.size;
        if (pad > 0 && !out(zeros, static_cast<size_t>(pad))) return false;
    }
    return out(zeros, 1024);
}

}  // namespace fc
