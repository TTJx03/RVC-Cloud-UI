// ============================================================================
//  bridge.h — PanelUI ↔ Python 核心的本地桥接客户端
//
//  协议见 docs/cpp-ui-bridge.md：回环 TCP + NDJSON（一行一个 JSON）。
//  本类在后台线程维护连接（自动重连、定时 ping），UI 线程只读
//  Snapshot()，永远不被网络阻塞。
// ============================================================================
#pragma once

#include <memory>
#include <string>

namespace panel {

struct BridgeSnapshot
{
    bool        connected = false;
    std::string summary;   // Python 端给出的状态摘要（UTF-8），供页脚显示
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

private:
    struct Impl;
    std::unique_ptr<Impl> impl_;
};

} // namespace panel
