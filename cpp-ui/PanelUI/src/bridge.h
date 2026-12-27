// ============================================================================
//  bridge.h — PanelUI ↔ Python 核心的本地桥接客户端
//
//  协议见 docs/cpp-ui-bridge.md：回环 TCP + NDJSON（一行一个 JSON）。
//  本类在后台线程维护连接（自动重连、定时 ping），UI 线程只读
//  Snapshot() 并通过 SendCommand() 投递命令，永远不被网络阻塞。
// ============================================================================
#pragma once

#include <cstdint>
#include <memory>
#include <string>
#include <map>
#include <vector>

namespace panel {

struct BridgeModel
{
    std::string name;
    std::string source;    // 本地 / 云端
    std::string state;     // 本地可用 / 使用中 …
    std::int64_t size = 0; // 字节
};

struct BridgeParamDef
{
    std::string key, label, page, unit, desc;
    double min = 0, max = 1, step = 0.01, def = 0;
};

struct BridgeFxParam
{
    std::string key, label, unit;
    double min = 0, max = 1, def = 0, value = 0;
};
struct BridgeFx
{
    std::string name, label;
    bool enabled = false;
    std::vector<BridgeFxParam> params;
};

struct BridgeSnapshot
{
    bool        connected = false;
    std::string summary;       // 页脚状态摘要（UTF-8）
    std::string mode;          // cloud / local
    std::string currentModel;  // 已选择的模型名（空 = 未选择）
    std::string lastError;     // 最近一次命令错误（空 = 无）
    std::string localModelsDir;
    std::vector<BridgeModel> models;        // 本地模型文件
    std::vector<BridgeModel> remoteModels;  // 服务器上的模型
    // 设备 / 会话状态
    std::string micDevice;
    std::string outputDevice;
    std::string bridgeDevice;  // 桥接专用设备，不与云端输出共用
    std::vector<std::string> inputDevices;
    std::vector<std::string> outputDevices;
    bool        serverConnected = false;
    bool        streaming = false;
    bool        audioActive = false;
    std::string busy;        // 正在执行的操作（空 = 空闲）
    std::string statusText;  // 最近一条状态消息
    double      rttMs = -1;
    double      inferenceMs = -1;
    double      bufferMs = 0;
    long long   dropped = 0;
    long long   underruns = 0;
    long long   recentDropped = 0, recentUnderruns = 0;
    double      e2eMs = -1;
    std::string loadedModel;
    bool        accelDetected = false, cudaGraph = false,
                prewarm = false, precisionOk = true,
                accelModelLoaded = false;
    std::string precision, accelPrecisionMode;
    std::string articulationStatus = "云端干声: 未检测";
    bool        recordingActive = false;
    double      recordingElapsed = 0, recordingPeakDb = -120;
    // 参数页
    std::vector<BridgeParamDef> paramDefs;
    std::map<std::string, double> params;
    std::string f0Method;
    std::string precisionMode;
    std::vector<std::string> presetNames;
    std::string lastPreset;
    bool        wasapiExclusive = false;
    bool        articulation = false;
    std::vector<BridgeFx> fx;
    // 云端页
    std::string cloudPreset, cloudPresetHint, cloudHost, cloudPort,
        cloudUser, cloudKeyPath, sshCommand, cloudInstallDir, gpuType;
    std::vector<std::string> cloudPresets, gpuTypes, cloudLog;
    bool hasPassword = false, hasToken = false, tunnelActive = false;
    std::string hostKeyHostname, hostKeyName, hostKeyFingerprint;
    bool deployRunning = false, deployDone = false, deployOk = false;
    int deployElapsed = 0;
    std::string deployStep, deployMessage = "尚未部署";
    std::string autodlEndpoint, autodlBalance = "余额: 未查询";
    bool hasAutodlToken = false;
    std::string cloudNotes;
    // 本地桥接
    std::string esp32Ip;
    bool bridgeRunning = false, bridgeAck = false;
    double bridgeRttMs = -1;
    long long bridgePackets = 0, bridgeSendErrors = 0;
    std::string bridgeStatus = "桥接: 未启动";
};

class BridgeClient
{
public:
    BridgeClient();
    ~BridgeClient();

    BridgeClient(const BridgeClient&) = delete;
    BridgeClient& operator=(const BridgeClient&) = delete;

    // 读取环境变量 RVCLINK_UI_BRIDGE_PORT / RVCLINK_UI_BRIDGE_TOKEN，
    // 未设置时用默认端口 18765、无 token。重复调用无副作用。
    void Start();
    void Stop();

    BridgeSnapshot Snapshot() const;

    // 投递一条命令（paramsJson 为 JSON 对象文本，如 {"mode":"local"}）。
    // 未连接时直接丢弃并返回 false，避免重连后突然执行旧点击。
    bool SendCommand(const std::string& method,
                     const std::string& paramsJson);

private:
    struct Impl;
    std::unique_ptr<Impl> impl_;
};

} // namespace panel
