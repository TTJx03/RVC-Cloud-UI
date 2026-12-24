#include "themereveal.h"
#include <d3dcompiler.h>
#include <cmath>

namespace panel {
using Microsoft::WRL::ComPtr;

namespace {
constexpr char kRevealShader[] = R"(
cbuffer Wave : register(b0) { float2 origin; float radius; float feather; };
Texture2D oldFrame : register(t0);
Texture2D newFrame : register(t1);
float4 VS(uint vertex : SV_VertexID) : SV_POSITION {
    float2 uv = float2((vertex << 1) & 2, vertex & 2);
    return float4(uv * float2(2, -2) + float2(-1, 1), 0, 1);
}
float4 PS(float4 p : SV_POSITION) : SV_TARGET {
    float inside = 1 - smoothstep(radius - feather, radius + feather, distance(p.xy, origin));
    int3 pixel = int3(p.xy, 0);
    return lerp(oldFrame.Load(pixel), newFrame.Load(pixel), inside);
}
)";
}

bool ThemeReveal::CreateProgram(ID3D11Device* device)
{
    if (constants_) return true;
    ComPtr<ID3DBlob> vsCode, psCode;
    auto compile = [](const char* entry, const char* profile, ID3DBlob** code) {
        return D3DCompile(kRevealShader, sizeof(kRevealShader) - 1, "theme-reveal", nullptr,
                          nullptr, entry, profile, D3DCOMPILE_OPTIMIZATION_LEVEL3, 0, code, nullptr);
    };
    if (FAILED(compile("VS", "vs_4_0", vsCode.GetAddressOf())) ||
        FAILED(compile("PS", "ps_4_0", psCode.GetAddressOf())) ||
        FAILED(device->CreateVertexShader(vsCode->GetBufferPointer(), vsCode->GetBufferSize(),
                                          nullptr, vs_.ReleaseAndGetAddressOf())) ||
        FAILED(device->CreatePixelShader(psCode->GetBufferPointer(), psCode->GetBufferSize(),
                                         nullptr, ps_.ReleaseAndGetAddressOf()))) return false;
    D3D11_BUFFER_DESC desc{};
    desc.ByteWidth = 4 * sizeof(float);
    desc.BindFlags = D3D11_BIND_CONSTANT_BUFFER;
    return SUCCEEDED(device->CreateBuffer(&desc, nullptr, constants_.GetAddressOf()));
}

bool ThemeReveal::CreateImages(ID3D11Device* device, ID3D11Texture2D* source)
{
    if (nextTarget_) return true;
    D3D11_TEXTURE2D_DESC desc{};
    source->GetDesc(&desc);
    desc.MiscFlags = 0;
    desc.BindFlags = D3D11_BIND_SHADER_RESOURCE;
    if (FAILED(device->CreateTexture2D(&desc, nullptr, &previous_)) ||
        FAILED(device->CreateShaderResourceView(previous_.Get(), nullptr, &previousView_))) return false;
    desc.BindFlags |= D3D11_BIND_RENDER_TARGET;
    ComPtr<ID3D11Texture2D> next;
    return SUCCEEDED(device->CreateTexture2D(&desc, nullptr, &next)) &&
           SUCCEEDED(device->CreateShaderResourceView(next.Get(), nullptr, &nextView_)) &&
           SUCCEEDED(device->CreateRenderTargetView(next.Get(), nullptr, &nextTarget_));
}

void ThemeReveal::Start(ID3D11Device* device, ID3D11DeviceContext* context,
                       ID3D11RenderTargetView* displayed, const FrameCtx& frame, float duration)
{
    if (active_) return;
    ComPtr<ID3D11Resource> resource;
    ComPtr<ID3D11Texture2D> source;
    displayed->GetResource(&resource);
    if (duration <= 0 || FAILED(resource.As(&source)) || !CreateProgram(device) ||
        !CreateImages(device, source.Get()))
    {
        Cancel();
        return;
    }
    // The outgoing image must contain a single, fully settled theme.
    context->OMSetRenderTargets(0, nullptr, nullptr);
    context->CopyResource(previous_.Get(), source.Get());
    origin_ = frame.themeOrigin;
    size_ = frame.screen;
    reach_ = 0;
    auto include = [&](const RoundedBounds& b) {
        if (b.right <= b.left || b.bottom <= b.top) return;
        const float dx = fmaxf(fabsf(origin_.x - b.left), fabsf(origin_.x - b.right));
        const float dy = fmaxf(fabsf(origin_.y - b.top), fabsf(origin_.y - b.bottom));
        reach_ = fmaxf(reach_, hypotf(dx, dy));
    };
    const auto& panel = frame.shape.panel;
    for (int x : {panel.left, panel.right})
        for (int y : {panel.top, panel.bottom})
        {
            const ImVec2 point = frame.shape.Map({float(x), float(y)});
            reach_ = fmaxf(reach_, hypotf(point.x - origin_.x, point.y - origin_.y));
        }
    include(frame.shape.rail);
    for (const auto& hint : frame.shape.hints) include(hint);
    started_ = frame.now;
    duration_ = duration;
    progress_ = 0;
    active_ = true;
}

void ThemeReveal::Advance(double now, bool animate)
{
    if (!active_) return;
    progress_ = float((now - started_) / duration_);
    if (!animate || progress_ >= 1.0f) Cancel();
}

ID3D11RenderTargetView* ThemeReveal::FrameTarget(ID3D11RenderTargetView* normal) const
{
    return active_ ? nextTarget_.Get() : normal;
}

void ThemeReveal::Composite(ID3D11DeviceContext* context, ID3D11RenderTargetView* target) const
{
    if (!active_) return;
    const float t = progress_ * progress_ * (3.0f - 2.0f * progress_);
    const float feather = fmaxf(1.5f, reach_ * 0.004f);
    const float params[4] = {origin_.x, origin_.y, (reach_ + 2 * feather) * t - feather, feather};
    context->UpdateSubresource(constants_.Get(), 0, nullptr, params, 0, 0);
    context->OMSetRenderTargets(1, &target, nullptr);
    context->OMSetBlendState(nullptr, nullptr, 0xffffffff);
    context->OMSetDepthStencilState(nullptr, 0);
    context->RSSetState(nullptr);
    D3D11_VIEWPORT viewport{0, 0, size_.x, size_.y, 0, 1};
    context->RSSetViewports(1, &viewport);
    context->IASetInputLayout(nullptr);
    context->IASetPrimitiveTopology(D3D11_PRIMITIVE_TOPOLOGY_TRIANGLELIST);
    context->VSSetShader(vs_.Get(), nullptr, 0);
    context->PSSetShader(ps_.Get(), nullptr, 0);
    context->PSSetConstantBuffers(0, 1, constants_.GetAddressOf());
    ID3D11ShaderResourceView* sources[] = {previousView_.Get(), nextView_.Get()};
    context->PSSetShaderResources(0, 2, sources);
    context->Draw(3, 0);
    ID3D11ShaderResourceView* none[2]{};
    context->PSSetShaderResources(0, 2, none);
}

void ThemeReveal::Cancel()
{
    active_ = false;
    nextTarget_.Reset();
    nextView_.Reset();
    previousView_.Reset();
    previous_.Reset();
}
} // namespace panel
