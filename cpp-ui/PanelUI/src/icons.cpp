// ============================================================================
//  icons.cpp
// ============================================================================
#include "icons.h"
#include "draw2d.h"
#include "theme.h"

#include <cmath>

namespace panel {

namespace {

const float kPi = 3.14159265358979323846f;

struct IconSpace
{
    ImVec2 c;
    float  s;        // 24 -> size 的缩放
    float  thick;

    ImVec2 P(float x, float y) const
    {
        return ImVec2(c.x + (x - 12.0f) * s, c.y + (y - 12.0f) * s);
    }
};

// 在 24x24 空间里描一条折线
void Poly(ImDrawList* dl, const IconSpace& sp, const float* xy, int n, ImU32 col, bool closed)
{
    ImVec2 pts[64];
    if (n > 64) n = 64;
    for (int i = 0; i < n; ++i) pts[i] = sp.P(xy[i * 2], xy[i * 2 + 1]);
    d2d::StrokePolyline(dl, pts, n, col, sp.thick, closed);
}

// 24x24 空间里的圆弧，角度按屏幕坐标（y 向下）
void Arc(ImDrawList* dl, const IconSpace& sp, float cx, float cy, float r,
         float a0, float a1, ImU32 col)
{
    ImVec2 pts[40];
    int n = 0;
    for (int i = 0; i < 24; ++i)
    {
        float t = (float)i / 23.0f;
        float a = a0 + (a1 - a0) * t;
        pts[n++] = sp.P(cx + cosf(a) * r, cy + sinf(a) * r);
    }
    d2d::StrokePolyline(dl, pts, n, col, sp.thick, false);
}

} // namespace

void DrawIcon(ImDrawList* dl, IconId id, ImVec2 center, float size, ImU32 col)
{
    IconSpace sp;
    sp.c     = center;
    sp.s     = size / 24.0f;
    sp.thick = 1.6f * sp.s;
    if (sp.thick < 1.0f) sp.thick = 1.0f;

    switch (id)
    {
    case IconId::Mic:
    {
        // 麦克风：圆角胶囊 + U 形支架 + 底座
        dl->AddRect(sp.P(9.2f, 3.2f), sp.P(14.8f, 13.2f), col,
                    2.8f * sp.s, 0, sp.thick);
        Arc(dl, sp, 12.0f, 12.6f, 6.2f, 0.0f, kPi, col);
        const float stem[] = { 12, 18.8f, 12, 21.2f };
        Poly(dl, sp, stem, 2, col, false);
        const float base[] = { 8.4f, 21.2f, 15.6f, 21.2f };
        Poly(dl, sp, base, 2, col, false);
        break;
    }
    case IconId::Sliders:
    {
        // 参数滑杆：三条横轨 + 错落的圆形旋钮
        const float tracks[] = { 4, 7, 20, 7, 4, 12, 20, 12,
                                 4, 17, 20, 17 };
        for (int i = 0; i < 3; ++i)
        {
            const float line[] = { tracks[i * 4], tracks[i * 4 + 1],
                                   tracks[i * 4 + 2], tracks[i * 4 + 3] };
            Poly(dl, sp, line, 2, col, false);
        }
        dl->AddCircleFilled(sp.P(15.0f, 7.0f), 2.3f * sp.s, col);
        dl->AddCircleFilled(sp.P(9.0f, 12.0f), 2.3f * sp.s, col);
        dl->AddCircleFilled(sp.P(13.0f, 17.0f), 2.3f * sp.s, col);
        break;
    }
    case IconId::Cloud:
    {
        // 云朵：两段圆弧 + 底边
        Arc(dl, sp, 9.0f, 15.5f, 4.2f, kPi * 0.5f, kPi * 1.55f, col);
        Arc(dl, sp, 14.5f, 12.0f, 5.0f, kPi * 1.05f, kPi * 2.05f, col);
        const float base[] = { 7.2f, 19.7f, 18.6f, 19.7f };
        Poly(dl, sp, base, 2, col, false);
        Arc(dl, sp, 18.6f, 16.2f, 3.5f, -kPi * 0.45f, kPi * 0.5f, col);
        break;
    }
    case IconId::General:
    {
        // M4 10.6 L12 4 L20 10.6 V19 a1.4 -> 18.6 20.4 h-3.4 v-5.2 H8.8 v5.2 H5.4 a1.4 -> 4 19 z
        Arc(dl, sp, 18.6f, 19.0f, 1.4f, 0.0f, kPi * 0.5f, col);              // 右上圆角
        Arc(dl, sp, 5.4f, 19.0f, 1.4f, kPi * 0.5f, kPi, col);                // 左下圆角
        const float roof[] = { 4, 10.6f, 12, 4, 20, 10.6f };
        Poly(dl, sp, roof, 3, col, false);
        const float body[] = { 20, 10.6f, 20, 19, 18.6f, 20.4f };
        Poly(dl, sp, body, 3, col, false);
        const float door[] = { 18.6f, 20.4f, 15.2f, 20.4f, 15.2f, 15.2f,
                               8.8f, 15.2f, 8.8f, 20.4f, 5.4f, 20.4f };
        Poly(dl, sp, door, 6, col, false);
        const float left[] = { 5.4f, 20.4f, 4, 19, 4, 10.6f };
        Poly(dl, sp, left, 3, col, false);
        break;
    }
    case IconId::Look:
    {
        d2d::StrokeCircle(dl, sp.P(12, 12), 7.6f * sp.s, col, sp.thick);
        ImU32 half = WithAlpha(col, AlphaOf(col) * 0.55f);
        dl->PathArcTo(sp.P(12, 12), 7.6f * sp.s, -kPi * 0.5f, kPi * 0.5f, 24);
        dl->PathFillConvex(half);
        break;
    }
    case IconId::Motion:
    {
        const float bolt[] = { 13.4f, 3.2f, 5.8f, 13.4f, 11.1f, 13.4f,
                               10.0f, 20.8f, 18.0f, 10.2f, 12.6f, 10.2f };
        Poly(dl, sp, bolt, 6, col, true);
        break;
    }
    case IconId::Layout:
    {
        const float r = 1.6f * sp.s;
        const float cells[4][2] = { { 4, 4 }, { 13, 4 }, { 4, 13 }, { 13, 13 } };
        for (int i = 0; i < 4; ++i)
        {
            ImVec2 a = sp.P(cells[i][0], cells[i][1]);
            ImVec2 b = sp.P(cells[i][0] + 7.0f, cells[i][1] + 7.0f);
            dl->AddRect(a, b, col, r, 0, sp.thick);
        }
        break;
    }
    case IconId::Type:
    {
        const float t1[] = { 5, 19, 5, 7, 11, 7 };
        Poly(dl, sp, t1, 3, col, false);
        const float t2[] = { 8, 7, 8, 19 };
        Poly(dl, sp, t2, 2, col, false);
        const float a1[] = { 15, 19, 18, 7, 21, 19 };
        Poly(dl, sp, a1, 3, col, false);
        const float a2[] = { 16.2f, 15, 19.8f, 15 };
        Poly(dl, sp, a2, 2, col, false);
        break;
    }
    case IconId::Data:
    {
        const float bars[] = { 4, 19, 4, 9,    9.3f, 19, 9.3f, 5,
                               14.7f, 19, 14.7f, 12,  20, 19, 20, 15 };
        for (int i = 0; i < 4; ++i)
            Poly(dl, sp, &bars[i * 4], 2, col, false);
        break;
    }
    case IconId::Keys:
    {
        ImVec2 a = sp.P(3, 6);
        ImVec2 b = sp.P(21, 18);
        dl->AddRect(a, b, col, 2.6f * sp.s, 0, sp.thick);
        const float keys[] = { 6.5f, 10, 7.5f, 10,  9.5f, 10, 10.5f, 10,
                               12.5f, 10, 13.5f, 10, 15.5f, 10, 17.5f, 10 };
        for (int i = 0; i < 4; ++i)
            Poly(dl, sp, &keys[i * 4], 2, col, false);
        const float space[] = { 8, 14, 16, 14 };
        Poly(dl, sp, space, 2, col, false);
        break;
    }
    case IconId::About:
    {
        d2d::StrokeCircle(dl, sp.P(12, 12), 8.4f * sp.s, col, sp.thick);
        const float stem[] = { 12, 11, 12, 16.6f };
        Poly(dl, sp, stem, 2, col, false);
        dl->AddCircleFilled(sp.P(12, 7.8f), sp.thick * 0.5f, col, 8);
        break;
    }
    case IconId::ArrowsHorizontal:
    case IconId::ArrowsVertical:
    {
        auto point = [&](float along, float across) {
            return id == IconId::ArrowsHorizontal ? sp.P(along, across) : sp.P(across, along);
        };
        dl->AddLine(point(3,12), point(21,12), col, sp.thick);
        const ImVec2 first[] = {point(8,7), point(3,12), point(8,17)};
        const ImVec2 last[] = {point(16,7), point(21,12), point(16,17)};
        d2d::StrokePolyline(dl, first, 3, col, sp.thick, false);
        d2d::StrokePolyline(dl, last, 3, col, sp.thick, false);
        break;
    }
    case IconId::Phone:
    {
        dl->AddRect(sp.P(7.5f, 3.0f), sp.P(16.5f, 21.0f), col,
                    2.2f * sp.s, 0, sp.thick);
        const float speaker[] = { 10.6f, 6.0f, 13.4f, 6.0f };
        Poly(dl, sp, speaker, 2, col, false);
        dl->AddCircleFilled(sp.P(12.0f, 18.2f), 1.05f * sp.s, col);
        break;
    }
    case IconId::Back:
    {
        const float shaft[] = { 20, 12, 5, 12 };
        Poly(dl, sp, shaft, 2, col, false);
        const float head[] = { 11, 5.5f, 4.5f, 12, 11, 18.5f };
        Poly(dl, sp, head, 3, col, false);
        break;
    }
    case IconId::Palette:
    {
        Arc(dl, sp, 12.0f, 12.0f, 8.2f, kPi * 0.15f, kPi * 1.85f, col);
        Arc(dl, sp, 15.8f, 15.8f, 3.4f, -kPi * 0.35f, kPi * 0.85f, col);
        dl->AddCircleFilled(sp.P(8.2f, 9.0f), 1.25f * sp.s, col);
        dl->AddCircleFilled(sp.P(12.6f, 7.2f), 1.25f * sp.s, col);
        dl->AddCircleFilled(sp.P(16.4f, 10.2f), 1.25f * sp.s, col);
        dl->AddCircleFilled(sp.P(8.0f, 14.6f), 1.25f * sp.s, col);
        break;
    }
    case IconId::Gear:
    {
        // 齿轮：8 齿外轮廓 + 中心圆孔（与太阳图标明显区分）
        ImVec2 pts[32];
        int n = 0;
        for (int i = 0; i < 8; ++i)
        {
            const float a = i * kPi * 0.25f;
            const float angles[4] = { a - 0.16f, a - 0.16f,
                                      a + 0.16f, a + 0.16f };
            const float radii[4] = { 6.6f, 9.4f, 9.4f, 6.6f };
            for (int j = 0; j < 4; ++j)
                pts[n++] = sp.P(12 + cosf(angles[j]) * radii[j],
                                12 + sinf(angles[j]) * radii[j]);
        }
        d2d::StrokePolyline(dl, pts, n, col, sp.thick, true);
        d2d::StrokeCircle(dl, sp.P(12, 12), 3.2f * sp.s, col,
                          sp.thick);
        break;
    }
    case IconId::Bridge:
    {
        dl->AddRect(sp.P(3.0f, 8.0f), sp.P(8.6f, 16.0f), col,
                    1.8f * sp.s, 0, sp.thick);
        dl->AddRect(sp.P(15.4f, 8.0f), sp.P(21.0f, 16.0f), col,
                    1.8f * sp.s, 0, sp.thick);
        const float top[] = { 8.6f, 10.2f, 15.4f, 10.2f };
        Poly(dl, sp, top, 2, col, false);
        const float bot[] = { 15.4f, 13.8f, 8.6f, 13.8f };
        Poly(dl, sp, bot, 2, col, false);
        const float ah1[] = { 13.2f, 8.2f, 15.4f, 10.2f, 13.2f, 12.2f };
        Poly(dl, sp, ah1, 3, col, false);
        const float ah2[] = { 10.8f, 11.8f, 8.6f, 13.8f, 10.8f, 15.8f };
        Poly(dl, sp, ah2, 3, col, false);
        break;
    }
    case IconId::Direct:
    {
        dl->AddRect(sp.P(7.5f, 3.0f), sp.P(16.5f, 21.0f), col,
                    2.2f * sp.s, 0, sp.thick);
        const float bolt[] = { 13.2f, 7.0f, 10.2f, 12.6f, 12.2f, 12.6f,
                               11.2f, 17.4f, 14.4f, 11.4f, 12.4f, 11.4f };
        Poly(dl, sp, bolt, 6, col, true);
        break;
    }
    case IconId::Sun:
    {
        d2d::StrokeCircle(dl, center, 4.3f * sp.s, col, sp.thick);
        for (int i = 0; i < 8; ++i)
        {
            const float angle = i * kPi * 0.25f;
            const float x = cosf(angle), y = sinf(angle);
            dl->AddLine(sp.P(12 + 7.4f * x, 12 + 7.4f * y),
                        sp.P(12 + 10.0f * x, 12 + 10.0f * y), col, sp.thick);
        }
        break;
    }
    case IconId::Moon:
    {
        const ImVec2 tip = sp.P(10.4f, 3.5f);
        dl->PathLineTo(tip);
        dl->PathBezierCubicCurveTo(sp.P(8.0f, 7.0f), sp.P(8.6f, 11.8f), sp.P(11.9f, 14.4f));
        dl->PathBezierCubicCurveTo(sp.P(14.4f, 16.4f), sp.P(18.0f, 16.7f), sp.P(20.7f, 15.3f));
        dl->PathBezierCubicCurveTo(sp.P(19.3f, 19.7f), sp.P(14.7f, 22.2f), sp.P(10.1f, 21.0f));
        dl->PathBezierCubicCurveTo(sp.P(5.3f, 19.8f), sp.P(2.3f, 15.0f), sp.P(3.6f, 10.2f));
        dl->PathBezierCubicCurveTo(sp.P(4.4f, 6.9f), sp.P(6.9f, 4.4f), tip);
        dl->PathStroke(col, ImDrawFlags_None, sp.thick);
        break;
    }
    }
}

} // namespace panel
