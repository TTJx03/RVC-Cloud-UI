#pragma once

#include <d3d11.h>
#include <wrl/client.h>
#include "panel.h"

namespace panel {

class PanelTilt
{
public:
    bool Prepare(ID3D11Device* device, UINT width, UINT height);
    void Render(ID3D11DeviceContext* context, ID3D11RenderTargetView* target,
                ImDrawData* data, ImDrawList* panelList, const WindowShape& shape);
private:
    bool CreateProgram(ID3D11Device* device);
    Microsoft::WRL::ComPtr<ID3D11VertexShader> vs_;
    Microsoft::WRL::ComPtr<ID3D11PixelShader> ps_;
    Microsoft::WRL::ComPtr<ID3D11Buffer> constants_;
    Microsoft::WRL::ComPtr<ID3D11SamplerState> sampler_;
    Microsoft::WRL::ComPtr<ID3D11RenderTargetView> surface_;
    Microsoft::WRL::ComPtr<ID3D11ShaderResourceView> texture_;
    UINT width_ = 0, height_ = 0;
    ImDrawData plane_, foreground_;
};

} // namespace panel
