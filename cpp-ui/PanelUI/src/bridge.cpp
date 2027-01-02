// ============================================================================
//  bridge.cpp — 见 bridge.h / docs/cpp-ui-bridge.md
// ============================================================================
#include "bridge.h"

#include <atomic>
#include <chrono>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <map>
#include <mutex>
#include <queue>
#include <thread>
#include <utility>
#include <vector>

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

// 本进程 exe 所在目录（UTF-8）。模型文件夹建在 exe 旁边，
// 与 RVCCloud 打包版一致，不往 C 盘用户目录塞。
std::string ExeDirUtf8()
{
#ifdef _WIN32
    wchar_t path[MAX_PATH] = {};
    const DWORD n = GetModuleFileNameW(nullptr, path, MAX_PATH);
    if (n == 0 || n >= MAX_PATH) return {};
    std::wstring wide(path, n);
    const size_t slash = wide.find_last_of(L"\\/");
    if (slash != std::wstring::npos) wide.resize(slash);
    const int bytes = WideCharToMultiByte(CP_UTF8, 0, wide.c_str(),
                                          (int)wide.size(), nullptr, 0,
                                          nullptr, nullptr);
    if (bytes <= 0) return {};
    std::string out((size_t)bytes, '\0');
    WideCharToMultiByte(CP_UTF8, 0, wide.c_str(), (int)wide.size(),
                        out.data(), bytes, nullptr, nullptr);
    return out;
#else
    char path[4096] = {};
    const ssize_t n = readlink("/proc/self/exe", path, sizeof(path) - 1);
    if (n <= 0) return {};
    std::string out(path, (size_t)n);
    const size_t slash = out.find_last_of('/');
    if (slash != std::string::npos) out.resize(slash);
    return out;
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

// ------------------------------------------------------------------
// 极简 JSON 解析器：只解析我们自己 Python 端生成的 NDJSON。
// 支持对象/数组/字符串（含 \uXXXX 转 UTF-8）/数字/布尔/null。
// ------------------------------------------------------------------
struct Json
{
    enum Type { Null, Bool, Number, String, Array, Object } type = Null;
    bool boolean = false;
    double number = 0;
    std::string str;
    std::vector<Json> items;
    std::map<std::string, Json> fields;

    const Json* Find(const char* key) const
    {
        if (type != Object) return nullptr;
        auto it = fields.find(key);
        return it == fields.end() ? nullptr : &it->second;
    }
    std::string Str(const char* key) const
    {
        const Json* v = Find(key);
        return (v && v->type == String) ? v->str : std::string();
    }
};

struct JsonParser
{
    const char* p;
    const char* end;
    bool ok = true;

    void SkipWs()
    {
        while (p < end && (*p == ' ' || *p == '\t' || *p == '\r' || *p == '\n'))
            ++p;
    }
    bool Eat(char c)
    {
        SkipWs();
        if (p < end && *p == c) { ++p; return true; }
        return false;
    }
    static void AppendUtf8(std::string& out, unsigned cp)
    {
        if (cp < 0x80) out += static_cast<char>(cp);
        else if (cp < 0x800)
        {
            out += static_cast<char>(0xC0 | (cp >> 6));
            out += static_cast<char>(0x80 | (cp & 0x3F));
        }
        else if (cp < 0x10000)
        {
            out += static_cast<char>(0xE0 | (cp >> 12));
            out += static_cast<char>(0x80 | ((cp >> 6) & 0x3F));
            out += static_cast<char>(0x80 | (cp & 0x3F));
        }
        else
        {
            out += static_cast<char>(0xF0 | (cp >> 18));
            out += static_cast<char>(0x80 | ((cp >> 12) & 0x3F));
            out += static_cast<char>(0x80 | ((cp >> 6) & 0x3F));
            out += static_cast<char>(0x80 | (cp & 0x3F));
        }
    }
    unsigned ParseHex4()
    {
        unsigned v = 0;
        for (int i = 0; i < 4 && p < end; ++i, ++p)
        {
            v <<= 4;
            if (*p >= '0' && *p <= '9') v |= unsigned(*p - '0');
            else if (*p >= 'a' && *p <= 'f') v |= unsigned(*p - 'a' + 10);
            else if (*p >= 'A' && *p <= 'F') v |= unsigned(*p - 'A' + 10);
            else { ok = false; return 0; }
        }
        return v;
    }
    std::string ParseString()
    {
        std::string out;
        if (!Eat('"')) { ok = false; return out; }
        while (p < end && *p != '"')
        {
            char c = *p++;
            if (c != '\\') { out += c; continue; }
            if (p >= end) { ok = false; break; }
            char e = *p++;
            switch (e)
            {
            case 'n': out += '\n'; break;
            case 'r': out += '\r'; break;
            case 't': out += '\t'; break;
            case 'b': out += '\b'; break;
            case 'f': out += '\f'; break;
            case 'u':
            {
                unsigned cp = ParseHex4();
                if (cp >= 0xD800 && cp <= 0xDBFF &&
                    p + 1 < end && p[0] == '\\' && p[1] == 'u')
                {
                    p += 2;
                    unsigned lo = ParseHex4();
                    if (lo >= 0xDC00 && lo <= 0xDFFF)
                        cp = 0x10000 + ((cp - 0xD800) << 10) + (lo - 0xDC00);
                }
                AppendUtf8(out, cp);
                break;
            }
            default: out += e; break;  // \" \\ \/
            }
        }
        if (p < end && *p == '"') ++p; else ok = false;
        return out;
    }
    Json ParseValue(int depth = 0)
    {
        Json v;
        if (depth > 64) { ok = false; return v; }
        SkipWs();
        if (p >= end) { ok = false; return v; }
        if (*p == '{')
        {
            v.type = Json::Object;
            ++p;
            if (Eat('}')) return v;
            while (ok)
            {
                std::string key = ParseString();
                if (!Eat(':')) { ok = false; break; }
                v.fields[key] = ParseValue(depth + 1);
                if (Eat('}')) break;
                if (!Eat(',')) { ok = false; break; }
            }
            return v;
        }
        if (*p == '[')
        {
            v.type = Json::Array;
            ++p;
            if (Eat(']')) return v;
            while (ok)
            {
                v.items.push_back(ParseValue(depth + 1));
                if (Eat(']')) break;
                if (!Eat(',')) { ok = false; break; }
            }
            return v;
        }
        if (*p == '"')
        {
            v.type = Json::String;
            v.str = ParseString();
            return v;
        }
        if (end - p >= 4 && std::strncmp(p, "true", 4) == 0)
        { p += 4; v.type = Json::Bool; v.boolean = true; return v; }
        if (end - p >= 5 && std::strncmp(p, "false", 5) == 0)
        { p += 5; v.type = Json::Bool; v.boolean = false; return v; }
        if (end - p >= 4 && std::strncmp(p, "null", 4) == 0)
        { p += 4; return v; }
        char* tail = nullptr;
        v.number = std::strtod(p, &tail);
        if (tail == p) { ok = false; return v; }
        p = tail;
        v.type = Json::Number;
        return v;
    }
};

bool ParseJson(const std::string& line, Json& out)
{
    JsonParser parser{line.data(), line.data() + line.size(), true};
    out = parser.ParseValue();
    return parser.ok;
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
    std::atomic<bool>  connectedFlag{false};

    std::mutex queueMutex;
    std::queue<std::pair<std::string, std::string>> commands;

    void SetDisconnected()
    {
        connectedFlag = false;
        {
            std::lock_guard<std::mutex> lock(queueMutex);
            std::queue<std::pair<std::string, std::string>> empty;
            commands.swap(empty);
        }
        std::lock_guard<std::mutex> lock(mutex);
        snapshot.connected = false;
        snapshot.summary.clear();
        snapshot.serverConnected = false;
        snapshot.streaming = false;
        snapshot.audioActive = false;
        snapshot.busy.clear();
    }

    // 把一行响应/事件合并进快照。state 对象出现在 result（命令
    // 响应）或 data（state 事件）里；ping 只有 summary。
    void ApplyLine(const std::string& line)
    {
        Json root;
        if (!ParseJson(line, root)) return;

        if (const Json* err = root.Find("error"))
        {
            std::lock_guard<std::mutex> lock(mutex);
            snapshot.lastError = err->Str("message");
            return;
        }
        const Json* state = root.Find("result");
        if (!state || state->type != Json::Object) state = root.Find("data");
        if (!state || state->type != Json::Object) return;

        std::lock_guard<std::mutex> lock(mutex);
        snapshot.connected = true;
        connectedFlag = true;
        snapshot.lastError.clear();
        if (const Json* v = state->Find("summary");
            v && v->type == Json::String)
            snapshot.summary = v->str;
        if (const Json* accel = state->Find("accel");
            accel && accel->type == Json::Object)
        {
            auto abool = [&accel](const char* k, bool& out) {
                if (const Json* v = accel->Find(k);
                    v && v->type == Json::Bool)
                    out = v->boolean;
            };
            abool("detected", snapshot.accelDetected);
            abool("cuda_graph", snapshot.cudaGraph);
            abool("prewarm", snapshot.prewarm);
            abool("precision_ok", snapshot.precisionOk);
            abool("model_loaded", snapshot.accelModelLoaded);
            snapshot.precision = accel->Str("precision");
            snapshot.accelPrecisionMode = accel->Str("precision_mode");
        }
        // ping/hello 的响应不带这些字段，不能被空值覆盖
        // （ping 每 5 秒一次，曾把已发现的 ESP32 IP 清空闪烁）
        if (const Json* v = state->Find("articulation_status");
            v && v->type == Json::String)
            snapshot.articulationStatus = v->str;
        if (const Json* v = state->Find("esp32_ip");
            v && v->type == Json::String)
            snapshot.esp32Ip = v->str;
        if (const Json* br = state->Find("bridge");
            br && br->type == Json::Object)
        {
            if (const Json* v = br->Find("running");
                v && v->type == Json::Bool)
                snapshot.bridgeRunning = v->boolean;
            if (const Json* v = br->Find("ack");
                v && v->type == Json::Bool)
                snapshot.bridgeAck = v->boolean;
            if (const Json* v = br->Find("rtt_ms");
                v && v->type == Json::Number)
                snapshot.bridgeRttMs = v->number;
            else snapshot.bridgeRttMs = -1;
            if (const Json* v = br->Find("packets");
                v && v->type == Json::Number)
                snapshot.bridgePackets = (long long)v->number;
            if (const Json* v = br->Find("send_errors");
                v && v->type == Json::Number)
                snapshot.bridgeSendErrors = (long long)v->number;
            snapshot.bridgeStatus = br->Str("status");
        }
        if (const Json* v = state->Find("last_preset");
            v && v->type == Json::String)
            snapshot.lastPreset = v->str;
        if (const Json* rec = state->Find("recording");
            rec && rec->type == Json::Object)
        {
            if (const Json* v = rec->Find("active");
                v && v->type == Json::Bool)
                snapshot.recordingActive = v->boolean;
            if (const Json* v = rec->Find("elapsed");
                v && v->type == Json::Number)
                snapshot.recordingElapsed = v->number;
            if (const Json* v = rec->Find("peak_db");
                v && v->type == Json::Number)
                snapshot.recordingPeakDb = v->number;
        }
        if (const Json* v = state->Find("mode");
            v && v->type == Json::String)
            snapshot.mode = v->str;
        if (const Json* v = state->Find("local_models_dir");
            v && v->type == Json::String)
            snapshot.localModelsDir = v->str;
        if (const Json* v = state->Find("current_model"))
            snapshot.currentModel =
                v->type == Json::String ? v->str : std::string();
        auto readModels = [](const Json* v,
                             std::vector<BridgeModel>& out) {
            if (!v || v->type != Json::Array) return;
            out.clear();
            for (const Json& m : v->items)
            {
                BridgeModel model;
                model.name = m.Str("name");
                model.source = m.Str("source");
                model.state = m.Str("state");
                if (const Json* size = m.Find("size");
                    size && size->type == Json::Number)
                    model.size = static_cast<std::int64_t>(size->number);
                if (!model.name.empty())
                    out.push_back(std::move(model));
            }
        };
        readModels(state->Find("models"), snapshot.models);
        readModels(state->Find("remote_models"), snapshot.remoteModels);
        auto readStr = [&](const char* key, std::string& out) {
            if (const Json* v = state->Find(key);
                v && v->type == Json::String)
                out = v->str;
        };
        auto readBool = [&](const char* key, bool& out) {
            if (const Json* v = state->Find(key);
                v && v->type == Json::Bool)
                out = v->boolean;
        };
        auto readList = [&](const char* key,
                            std::vector<std::string>& out) {
            if (const Json* v = state->Find(key);
                v && v->type == Json::Array)
            {
                out.clear();
                for (const Json& item : v->items)
                    if (item.type == Json::String)
                        out.push_back(item.str);
            }
        };
        readStr("mic_device", snapshot.micDevice);
        readStr("output_device", snapshot.outputDevice);
        readStr("bridge_device", snapshot.bridgeDevice);
        readStr("busy", snapshot.busy);
        readStr("status_text", snapshot.statusText);
        readBool("connected", snapshot.serverConnected);
        readBool("streaming", snapshot.streaming);
        readBool("audio_active", snapshot.audioActive);
        readList("input_devices", snapshot.inputDevices);
        readList("output_devices", snapshot.outputDevices);
        readList("preset_names", snapshot.presetNames);
        readBool("wasapi_exclusive", snapshot.wasapiExclusive);
        readBool("articulation_enabled", snapshot.articulation);
        if (const Json* defs = state->Find("param_defs");
            defs && defs->type == Json::Array)
        {
            snapshot.paramDefs.clear();
            for (const Json& d : defs->items)
            {
                BridgeParamDef def;
                def.key = d.Str("key");
                def.label = d.Str("label");
                def.page = d.Str("page");
                def.unit = d.Str("unit");
                def.desc = d.Str("desc");
                auto num = [&d](const char* k, double& out) {
                    if (const Json* v = d.Find(k);
                        v && v->type == Json::Number)
                        out = v->number;
                };
                num("min", def.min); num("max", def.max);
                num("step", def.step); num("default", def.def);
                if (!def.key.empty())
                    snapshot.paramDefs.push_back(std::move(def));
            }
        }
        if (const Json* params = state->Find("params");
            params && params->type == Json::Object)
        {
            for (const auto& [key, value] : params->fields)
            {
                if (value.type == Json::Number)
                    snapshot.params[key] = value.number;
                else if (key == "f0_method" &&
                         value.type == Json::String)
                    snapshot.f0Method = value.str;
                else if (key == "precision_mode" &&
                         value.type == Json::String)
                    snapshot.precisionMode = value.str;
            }
        }
        if (const Json* defs = state->Find("fx_defs");
            defs && defs->type == Json::Array)
        {
            const Json* fxValues = state->Find("fx");
            snapshot.fx.clear();
            for (const Json& d : defs->items)
            {
                BridgeFx fx;
                fx.name = d.Str("name");
                fx.label = d.Str("label");
                const Json* node = fxValues ? fxValues->Find(fx.name.c_str())
                                            : nullptr;
                if (node)
                    if (const Json* e = node->Find("enabled");
                        e && e->type == Json::Bool)
                        fx.enabled = e->boolean;
                if (const Json* ps = d.Find("params");
                    ps && ps->type == Json::Array)
                    for (const Json& pd : ps->items)
                    {
                        BridgeFxParam param;
                        param.key = pd.Str("key");
                        param.label = pd.Str("label");
                        param.unit = pd.Str("unit");
                        auto num = [&pd](const char* k, double& out) {
                            if (const Json* v = pd.Find(k);
                                v && v->type == Json::Number)
                                out = v->number;
                        };
                        num("min", param.min); num("max", param.max);
                        num("default", param.def);
                        param.value = param.def;
                        if (node)
                            if (const Json* v = node->Find(param.key.c_str());
                                v && v->type == Json::Number)
                                param.value = v->number;
                        fx.params.push_back(std::move(param));
                    }
                if (!fx.name.empty())
                    snapshot.fx.push_back(std::move(fx));
            }
        }
        if (const Json* cloud = state->Find("cloud");
            cloud && cloud->type == Json::Object)
        {
            auto cstr = [&cloud](const char* k, std::string& out) {
                if (const Json* v = cloud->Find(k);
                    v && v->type == Json::String)
                    out = v->str;
            };
            auto cbool = [&cloud](const char* k, bool& out) {
                if (const Json* v = cloud->Find(k);
                    v && v->type == Json::Bool)
                    out = v->boolean;
            };
            auto clist = [&cloud](const char* k,
                                  std::vector<std::string>& out) {
                if (const Json* v = cloud->Find(k);
                    v && v->type == Json::Array)
                {
                    out.clear();
                    for (const Json& item : v->items)
                        if (item.type == Json::String)
                            out.push_back(item.str);
                }
            };
            cstr("preset", snapshot.cloudPreset);
            cstr("preset_hint", snapshot.cloudPresetHint);
            cstr("host", snapshot.cloudHost);
            cstr("port", snapshot.cloudPort);
            cstr("user", snapshot.cloudUser);
            cstr("key_path", snapshot.cloudKeyPath);
            cstr("ssh_command", snapshot.sshCommand);
            cstr("install_dir", snapshot.cloudInstallDir);
            cstr("gpu_type", snapshot.gpuType);
            clist("presets", snapshot.cloudPresets);
            clist("gpu_types", snapshot.gpuTypes);
            clist("log", snapshot.cloudLog);
            cstr("autodl_endpoint", snapshot.autodlEndpoint);
            cstr("autodl_balance", snapshot.autodlBalance);
            cstr("notes", snapshot.cloudNotes);
            cbool("has_autodl_token", snapshot.hasAutodlToken);
            if (const Json* deploy = cloud->Find("deploy");
                deploy && deploy->type == Json::Object)
            {
                auto dbool = [&deploy](const char* k, bool& out) {
                    if (const Json* v = deploy->Find(k);
                        v && v->type == Json::Bool)
                        out = v->boolean;
                };
                dbool("running", snapshot.deployRunning);
                dbool("done", snapshot.deployDone);
                dbool("ok", snapshot.deployOk);
                snapshot.deployStep = deploy->Str("step");
                snapshot.deployMessage = deploy->Str("message");
                if (const Json* v = deploy->Find("elapsed");
                    v && v->type == Json::Number)
                    snapshot.deployElapsed = (int)v->number;
            }
            cbool("has_password", snapshot.hasPassword);
            cbool("has_token", snapshot.hasToken);
            cbool("tunnel_active", snapshot.tunnelActive);
        }
        // 只有完整 state 带 host_key_prompt（对象或 null）时才更新；
        // ping/hello 的局部响应不带此字段，不能把待确认的
        // 主机密钥弹窗每 5 秒清掉
        if (const Json* prompt = state->Find("host_key_prompt"))
        {
            if (prompt->type == Json::Object)
            {
                snapshot.hostKeyHostname = prompt->Str("hostname");
                snapshot.hostKeyName = prompt->Str("key_name");
                snapshot.hostKeyFingerprint =
                    prompt->Str("fingerprint");
            }
            else
            {
                snapshot.hostKeyHostname.clear();
                snapshot.hostKeyName.clear();
                snapshot.hostKeyFingerprint.clear();
            }
        }
        if (const Json* stats = state->Find("stats");
            stats && stats->type == Json::Object)
        {
            auto num = [&](const char* key, double& out) {
                if (const Json* v = stats->Find(key))
                    out = v->type == Json::Number ? v->number : -1;
            };
            num("rtt_ms", snapshot.rttMs);
            num("inference_ms", snapshot.inferenceMs);
            num("buffer_ms", snapshot.bufferMs);
            double dropped = 0, underruns = 0;
            num("dropped", dropped);
            num("underruns", underruns);
            snapshot.dropped = static_cast<long long>(dropped);
            snapshot.underruns = static_cast<long long>(underruns);
            double recentD = 0, recentU = 0;
            num("recent_dropped", recentD);
            num("recent_underruns", recentU);
            snapshot.recentDropped =
                static_cast<long long>(recentD);
            snapshot.recentUnderruns =
                static_cast<long long>(recentU);
            snapshot.e2eMs = -1;
            num("e2e_ms", snapshot.e2eMs);
            snapshot.loadedModel = stats->Str("loaded_model");
        }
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
        DWORD timeoutMs = 200;
        setsockopt(s, SOL_SOCKET, SO_RCVTIMEO,
                   reinterpret_cast<const char*>(&timeoutMs),
                   sizeof(timeoutMs));
#else
        timeval tv{0, 200000};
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
            ",\"exe_dir\":\"" + JsonEscape(ExeDirUtf8()) + "\""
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
                    ApplyLine(line);
                }
                if (buffer.size() > 1024 * 1024) break;  // 协议异常
            }

            // 投递 UI 线程排队的命令（模式切换/模型选择等）
            for (;;)
            {
                std::pair<std::string, std::string> cmd;
                {
                    std::lock_guard<std::mutex> lock(queueMutex);
                    if (commands.empty()) break;
                    cmd = std::move(commands.front());
                    commands.pop();
                }
                if (!request(cmd.first.c_str(), cmd.second)) goto done;
            }

            const auto now = std::chrono::steady_clock::now();
            if (now - lastPing >= std::chrono::seconds(5))
            {
                lastPing = now;
                if (!request("ping", "{}")) break;
            }
        }
    done:
        SetDisconnected();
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

bool BridgeClient::SendCommand(const std::string& method,
                               const std::string& paramsJson)
{
    if (!impl_->connectedFlag) return false;
    std::lock_guard<std::mutex> lock(impl_->queueMutex);
    impl_->commands.emplace(method, paramsJson);
    return true;
}

} // namespace panel
