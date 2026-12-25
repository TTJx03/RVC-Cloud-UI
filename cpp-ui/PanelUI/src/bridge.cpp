// ============================================================================
//  bridge.cpp — 见 bridge.h / docs/cpp-ui-bridge.md
// ============================================================================
#include "bridge.h"

#include <atomic>
#include <chrono>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <mutex>
#include <thread>

#ifdef _WIN32
#define WIN32_LEAN_AND_MEAN
#include <winsock2.h>
#include <ws2tcpip.h>
#pragma comment(lib, "ws2_32.lib")
using SocketHandle = SOCKET;
constexpr SocketHandle kInvalidSocket = INVALID_SOCKET;
#else
#include <arpa/inet.h>
#include <netinet/in.h>
#include <sys/socket.h>
#include <unistd.h>
using SocketHandle = int;
constexpr SocketHandle kInvalidSocket = -1;
#endif

namespace panel {

namespace {

void CloseSocket(SocketHandle s)
{
    if (s == kInvalidSocket) return;
#ifdef _WIN32
    closesocket(s);
#else
    ::close(s);
#endif
}

void ShutdownSocket(SocketHandle s)
{
    if (s == kInvalidSocket) return;
#ifdef _WIN32
    shutdown(s, SD_BOTH);
#else
    shutdown(s, SHUT_RDWR);
#endif
}

std::string EnvOr(const char* name, const char* fallback)
{
#ifdef _WIN32
    // getenv 在 MSVC + SDLCheck 下是 C4996 错误，用 _dupenv_s。
    char* v = nullptr;
    size_t len = 0;
    if (_dupenv_s(&v, &len, name) == 0 && v)
    {
        std::string value(v);
        std::free(v);
        if (!value.empty()) return value;
    }
    return fallback;
#else
    const char* v = std::getenv(name);
    return (v && *v) ? std::string(v) : std::string(fallback);
#endif
}

// 把字符串转义成 JSON 字符串内容（不含外层引号）。
std::string JsonEscape(const std::string& in)
{
    std::string out;
    for (char c : in)
    {
        switch (c)
        {
        case '"':  out += "\\\""; break;
        case '\\': out += "\\\\"; break;
        case '\n': out += "\\n";  break;
        case '\r': out += "\\r";  break;
        case '\t': out += "\\t";  break;
        default:
            if (static_cast<unsigned char>(c) < 0x20)
            {
                char buf[8];
                snprintf(buf, sizeof(buf), "\\u%04x", c);
                out += buf;
            }
            else out += c;
        }
    }
    return out;
}

// 从一行 JSON 里提取某个字符串字段。协议由我们自己的 Python 端
// 生成（ensure_ascii=False 的 UTF-8），这里只需正确处理转义，
// 不需要完整的 JSON 解析器；字段缺失时返回空串。
std::string JsonStringField(const std::string& line, const char* key)
{
    const std::string needle = std::string("\"") + key + "\"";
    size_t pos = line.find(needle);
    if (pos == std::string::npos) return {};
    pos = line.find(':', pos + needle.size());
    if (pos == std::string::npos) return {};
    ++pos;
    while (pos < line.size() && (line[pos] == ' ' || line[pos] == '\t')) ++pos;
    if (pos >= line.size() || line[pos] != '"') return {};
    ++pos;

    std::string out;
    for (; pos < line.size(); ++pos)
    {
        const char c = line[pos];
        if (c == '"') return out;
        if (c == '\\' && pos + 1 < line.size())
        {
            const char e = line[++pos];
            switch (e)
            {
            case 'n': out += '\n'; break;
            case 'r': out += '\r'; break;
            case 't': out += '\t'; break;
            case 'u':
                // Python 端 ensure_ascii=False，正常不会出现 \uXXXX；
                // 出现时跳过，避免把转义序列原样显示到界面上。
                if (pos + 4 < line.size()) pos += 4;
                break;
            default: out += e; break;  // \" \\ \/ 等
            }
        }
        else out += c;
    }
    return {};
}

bool SendAll(SocketHandle s, const std::string& data)
{
    size_t sent = 0;
    while (sent < data.size())
    {
        const int n = static_cast<int>(send(
            s, data.data() + sent,
            static_cast<int>(data.size() - sent), 0));
        if (n <= 0) return false;
        sent += static_cast<size_t>(n);
    }
    return true;
}

} // namespace

struct BridgeClient::Impl
{
    std::thread       worker;
    std::atomic<bool> stop{false};
    std::atomic<SocketHandle> socket{kInvalidSocket};

    mutable std::mutex mutex;
    BridgeSnapshot     snapshot;

    void SetSnapshot(bool connected, std::string summary)
    {
        std::lock_guard<std::mutex> lock(mutex);
        snapshot.connected = connected;
        if (!summary.empty()) snapshot.summary = std::move(summary);
        if (!connected) snapshot.summary.clear();
    }

    void SleepInterruptible(int ms)
    {
        for (int waited = 0; waited < ms && !stop; waited += 50)
            std::this_thread::sleep_for(std::chrono::milliseconds(50));
    }

    // 一次连接会话：hello → get_state → 定时 ping，直到断开。
    void Session(int port, const std::string& token)
    {
        SocketHandle s = ::socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
        if (s == kInvalidSocket) return;

        sockaddr_in addr{};
        addr.sin_family = AF_INET;
        addr.sin_port = htons(static_cast<unsigned short>(port));
        inet_pton(AF_INET, "127.0.0.1", &addr.sin_addr);

        if (connect(s, reinterpret_cast<sockaddr*>(&addr),
                    sizeof(addr)) != 0)
        {
            CloseSocket(s);
            return;
        }
        socket = s;

#ifdef _WIN32
        DWORD timeoutMs = 1000;
        setsockopt(s, SOL_SOCKET, SO_RCVTIMEO,
                   reinterpret_cast<const char*>(&timeoutMs),
                   sizeof(timeoutMs));
#else
        timeval tv{1, 0};
        setsockopt(s, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));
#endif

        long long nextId = 1;
        auto request = [&](const char* method, const std::string& params) {
            char head[96];
            snprintf(head, sizeof(head),
                     "{\"id\":%lld,\"method\":\"%s\",\"params\":",
                     nextId++, method);
            return SendAll(s, std::string(head) + params + "}\n");
        };

        const std::string helloParams =
            "{\"protocol\":1,\"client\":\"PanelUI\",\"client_version\":\"0.3\""
            ",\"token\":\"" + JsonEscape(token) + "\"}";
        bool ok = request("hello", helloParams) &&
                  request("get_state", "{}");
        if (!ok)
        {
            socket = kInvalidSocket;
            CloseSocket(s);
            return;
        }

        std::string buffer;
        auto lastPing = std::chrono::steady_clock::now();
        bool sawSummary = false;

        while (!stop)
        {
            char chunk[8192];
            const int n = static_cast<int>(recv(s, chunk, sizeof(chunk), 0));
            if (n == 0) break;                 // 对端关闭
            if (n < 0)
            {
#ifdef _WIN32
                if (WSAGetLastError() != WSAETIMEDOUT) break;
#else
                if (errno != EAGAIN && errno != EWOULDBLOCK) break;
#endif
            }
            else
            {
                buffer.append(chunk, static_cast<size_t>(n));
                size_t nl;
                while ((nl = buffer.find('\n')) != std::string::npos)
                {
                    const std::string line = buffer.substr(0, nl);
                    buffer.erase(0, nl + 1);
                    const std::string summary =
                        JsonStringField(line, "summary");
                    if (!summary.empty())
                    {
                        sawSummary = true;
                        SetSnapshot(true, summary);
                    }
                    else if (line.find("\"unauthorized\"") !=
                             std::string::npos)
                    {
                        // token 不对时重连也没有意义，但保持退避重试，
                        // 方便用户修正环境变量后自动恢复。
                        SetSnapshot(false, {});
                    }
                }
                if (buffer.size() > 1024 * 1024) break;  // 协议异常
            }

            const auto now = std::chrono::steady_clock::now();
            if (now - lastPing >= std::chrono::seconds(5))
            {
                lastPing = now;
                if (!request("ping", "{}")) break;
            }
        }

        if (sawSummary) SetSnapshot(false, {});
        socket = kInvalidSocket;
        CloseSocket(s);
    }

    void Run()
    {
#ifdef _WIN32
        WSADATA wsa{};
        if (WSAStartup(MAKEWORD(2, 2), &wsa) != 0) return;
#endif
        const int port = std::atoi(
            EnvOr("RVCLINK_UI_BRIDGE_PORT", "18765").c_str());
        const std::string token = EnvOr("RVCLINK_UI_BRIDGE_TOKEN", "");

        while (!stop)
        {
            Session(port > 0 ? port : 18765, token);
            if (!stop) SleepInterruptible(1000);  // 退避重连
        }
#ifdef _WIN32
        WSACleanup();
#endif
    }
};

BridgeClient::BridgeClient() : impl_(std::make_unique<Impl>()) {}

BridgeClient::~BridgeClient() { Stop(); }

void BridgeClient::Start()
{
    if (impl_->worker.joinable()) return;
    impl_->stop = false;
    impl_->worker = std::thread([this] { impl_->Run(); });
}

void BridgeClient::Stop()
{
    impl_->stop = true;
    ShutdownSocket(impl_->socket.load());
    if (impl_->worker.joinable()) impl_->worker.join();
}

BridgeSnapshot BridgeClient::Snapshot() const
{
    std::lock_guard<std::mutex> lock(impl_->mutex);
    return impl_->snapshot;
}

} // namespace panel
