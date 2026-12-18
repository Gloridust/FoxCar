// key=value 配置文件。所有配置项和默认值集中定义在 config.cpp 的表里，
// 未知的键会被警告但保留，方便以后扩展。
#pragma once

#include <map>
#include <mutex>
#include <string>
#include <vector>

namespace fc {

struct ConfigItem {
    const char* key;
    const char* def;
    bool runtime;  // 能否通过 /api/config 在线修改
    const char* help;
};

const std::vector<ConfigItem>& config_items();

class Config {
public:
    Config();
    bool load(const std::string& path, std::string* err = nullptr);
    bool parse(const std::string& text, std::string* err = nullptr);

    std::string get(const std::string& key) const;
    double get_double(const std::string& key) const;
    int get_int(const std::string& key) const;
    bool get_bool(const std::string& key) const;

    void set(const std::string& key, const std::string& value);
    bool has(const std::string& key) const;
    bool is_runtime(const std::string& key) const;
    std::map<std::string, std::string> all() const;

    // 生成带注释的示例配置文件
    static std::string example_text();

private:
    mutable std::mutex mu_;
    std::map<std::string, std::string> values_;
};

}  // namespace fc
