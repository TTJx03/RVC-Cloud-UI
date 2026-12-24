#include "paneltilt.h"
#include "imgui_impl_dx11.h"
#include <d3dcompiler.h>
#include <cmath>

namespace panel {
using Microsoft::WRL::ComPtr;

namespace {
constexpr char shader[] = R"(
cbuffer Plane : register(b0) {
    float2 center; float2 invSize;
    float3 plane; float cornerRadius;
    float2 depth; float2 halfSize;
    float2 lighting; float bevelWidth; float padding;
};
Texture2D panel : register(t0);
SamplerState linearBorder : register(s0);
float4 VS(uint vertex : SV_VertexID) : SV_POSITION {
    float2 uv = float2((vertex << 1) & 2, vertex & 2);
    return float4(uv * float2(2, -2) + float2(-1, 1), 0, 1);
}
float4 PS(float4 position : SV_POSITION) : SV_TARGET {
    float2 delta = position.xy - center;
    float2 local = float2(plane.z*delta.x - plane.y*delta.y, plane.x*delta.y - plane.y*delta.x);
    float w = plane.x*plane.z - plane.y*plane.y - dot(depth, local);
    if (w <= 0) return 0;
    local /= w;
    float4 color = panel.SampleLevel(linearBorder, (center + local) * invSize, 0);
    // Shade only the inside bevel, preserving the glass alpha and the hit-test outline.
    float2 inset = halfSize - abs(local);
    if (min(inset.x, inset.y) < cornerRadius + bevelWidth && color.a > 0) {
        float2 q = cornerRadius - inset;
        float2 corner = max(q, 0);
        float arc = length(corner);
        float distanceInside = cornerRadius - arc - min(max(q.x, q.y), 0);
        float rim = 1 - smoothstep(0, bevelWidth, max(distanceInside, 0));
        float2 normal = arc > 0.001f ? corner / max(arc, 0.001f) :
                        (q.x > q.y ? float2(1,0) : float2(0,1));
        float light = dot(normal * sign(local), lighting) * rim;
        color.rgb = lerp(color.rgb, color.a * float3(0.92,0.96,1), saturate(light) * 0.60f);
        color.rgb *= 1 - saturate(-light) * 0.47f;
    }
    return color;
}
)";
}

bool PanelTilt::CreateProgram(ID3D11Device* device)
{
    ComPtr<ID3DBlob> vs, ps;
    auto compile = [](const char* name, const char* profile, ID3DBlob** blob) {
        return D3DCompile(shader, sizeof(shader)-1, "panel-tilt", nullptr, nullptr, name,
                          profile, D3DCOMPILE_OPTIMIZATION_LEVEL3, 0, blob, nullptr);
    };
    D3D11_BUFFER_DESC buffer{};
    buffer.ByteWidth = 16 * sizeof(float);
    buffer.BindFlags = D3D11_BIND_CONSTANT_BUFFER;
    D3D11_SAMPLER_DESC filtering{};
    filtering.Filter = D3D11_FILTER_MIN_MAG_LINEAR_MIP_POINT;
    filtering.AddressU = filtering.AddressV = filtering.AddressW = D3D11_TEXTURE_ADDRESS_BORDER;
    filtering.ComparisonFunc = D3D11_COMPARISON_NEVER;
    filtering.MaxAnisotropy = 1;
    return SUCCEEDED(compile("VS", "vs_4_0", vs.GetAddressOf())) &&
           SUCCEEDED(compile("PS", "ps_4_0", ps.GetAddressOf())) &&
           SUCCEEDED(device->CreateVertexShader(vs->GetBufferPointer(), vs->GetBufferSize(), nullptr, vs_.ReleaseAndGetAddressOf())) &&
           SUCCEEDED(device->CreatePixelShader(ps->GetBufferPointer(), ps->GetBufferSize(), nullptr, ps_.ReleaseAndGetAddressOf())) &&
           SUCCEEDED(device->CreateBuffer(&buffer, nullptr, constants_.ReleaseAndGetAddressOf())) &&
           SUCCEEDED(device->CreateSamplerState(&filtering, sampler_.ReleaseAndGetAddressOf()));
}

bool PanelTilt::Prepare(ID3D11Device* device, UINT width, UINT height)
{
    if (!sampler_ && !CreateProgram(device)) return false;
    if (width_ == width && height_ == height && surface_) return true;
    D3D11_TEXTURE2D_DESC desc{};
    desc.Width = width; desc.Height = height;
    desc.MipLevels = desc.ArraySize = desc.SampleDesc.Count = 1;
    desc.Format = DXGI_FORMAT_B8G8R8A8_UNORM;
    desc.BindFlags = D3D11_BIND_RENDER_TARGET | D3D11_BIND_SHADER_RESOURCE;
    ComPtr<ID3D11Texture2D> image;
    ComPtr<ID3D11RenderTargetView> surface;
    ComPtr<ID3D11ShaderResourceView> texture;
    if (FAILED(device->CreateTexture2D(&desc, nullptr, &image)) ||
        FAILED(device->CreateRenderTargetView(image.Get(), nullptr, &surface)) ||
        FAILED(device->CreateShaderResourceView(image.Get(), nullptr, &texture))) return false;
    surface_ = std::move(surface); texture_ = std::move(texture);
    width_ = width; height_ = height;
    return true;
}

void PanelTilt::Render(ID3D11DeviceContext* context, ID3D11RenderTargetView* target,
                       ImDrawData* data, ImDrawList* panelList, const WindowShape& shape)
{
    if (!shape.Tilted())
    {
        ImGui_ImplDX11_RenderDrawData(data);
        return;
    }
    // Rasterize the panel with its normal scissor rectangles before projecting it.
    for (auto subset : {&plane_, &foreground_})
    {
        // Clear the frame's pointers and counts, retaining the draw-list array capacity.
        subset->Clear();
        subset->DisplayPos = data->DisplayPos;
        subset->DisplaySize = data->DisplaySize;
        subset->FramebufferScale = data->FramebufferScale;
        subset->OwnerViewport = data->OwnerViewport;
        subset->Valid = true;
    }
    plane_.Textures = data->Textures;
    for (auto list : data->CmdLists)
        (list == panelList ? plane_ : foreground_).AddDrawList(list);
    const float clear[4]{};
    context->OMSetRenderTargets(1, surface_.GetAddressOf(), nullptr);
    context->ClearRenderTargetView(surface_.Get(), clear);
    ImGui_ImplDX11_RenderDrawData(&plane_);

    const ImVec2 center = shape.Center();
    const auto& planeMap = shape.projection;
    const float halfW = (shape.panel.right - shape.panel.left) * 0.5f;
    const float halfH = (shape.panel.bottom - shape.panel.top) * 0.5f;
    const float lightScale = (3.0f / 0.25881905f) * fmaxf(halfW, halfH); // Normalize by sin(15 degrees).
    const float bevel = 3.5f * fminf(halfW / 415.0f, halfH / 280.0f);
    const float params[] = {center.x, center.y, 1.0f / width_, 1.0f / height_,
                            planeMap.xx, planeMap.xy, planeMap.yy, shape.panel.diameter * 0.5f,
                            planeMap.depthX, planeMap.depthY, halfW, halfH,
                            planeMap.depthX * lightScale, planeMap.depthY * lightScale, bevel, 0};
    context->UpdateSubresource(constants_.Get(), 0, nullptr, params, 0, 0);
    context->OMSetRenderTargets(1, &target, nullptr);
    context->OMSetBlendState(nullptr, nullptr, 0xffffffff);
    context->OMSetDepthStencilState(nullptr, 0);
    context->RSSetState(nullptr);
    D3D11_VIEWPORT viewport{0, 0, float(width_), float(height_), 0, 1};
    context->RSSetViewports(1, &viewport);
    context->IASetInputLayout(nullptr);
    context->IASetPrimitiveTopology(D3D11_PRIMITIVE_TOPOLOGY_TRIANGLELIST);
    context->VSSetShader(vs_.Get(), nullptr, 0);
    context->PSSetShader(ps_.Get(), nullptr, 0);
    context->PSSetConstantBuffers(0, 1, constants_.GetAddressOf());
    context->PSSetSamplers(0, 1, sampler_.GetAddressOf());
    context->PSSetShaderResources(0, 1, texture_.GetAddressOf());
    context->Draw(3, 0);
    ID3D11ShaderResourceView* none{};
    context->PSSetShaderResources(0, 1, &none);
    ImGui_ImplDX11_RenderDrawData(&foreground_);
}

} // namespace panel
