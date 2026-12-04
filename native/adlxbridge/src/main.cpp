// adlxbridge — tiny line-protocol server around AMD ADLX for the RX 6550M.
//
// The Python daemon keeps one adlxbridge process alive (`adlxbridge serve`) and
// exchanges one command per line on stdin, one JSON object per line on stdout.
// This avoids re-initialising ADLX (≈100 ms) on every telemetry tick.
//
// Commands (key=value tokens, no JSON parser needed):
//   info
//   metrics                         -> GPU metrics + FPS of the focused game
//   gfx   min=500 max=2400 mv=1050  -> IADLXManualGraphicsTuning2 (RDNA2)
//   vram  max=2250                  -> IADLXManualVRAMTuning2 max frequency
//   power pct=-20 tdc=-10           -> IADLXManualPowerTuning (% offset)
//   preset name=quiet|balanced|turbo|rage|powersaver
//   autotune mode=undervolt|ocgpu|ocvram
//   3d rsr=1 rsr_sharp=75 afmf=1 antilag=1 chill=1 chill_min=60 chill_max=90
//      boost=1 boost_res=70 ris=1 ris_sharp=60 frtc=1 frtc_fps=90
//   sam                              -> Smart Access Memory state
//   reset                           -> ResetToFactory
//   quit
//
// Build (Developer PowerShell, ADLX repo cloned next to this folder):
//   cmake -S . -B build -DADLX_ROOT=..\..\vendor\ADLX && cmake --build build --config Release

#include "SDK/ADLXHelper/Windows/Cpp/ADLXHelper.h"
#include "SDK/Include/I3DSettings.h"
#include "SDK/Include/I3DSettings1.h"
#include "SDK/Include/IGPUAutoTuning.h"
#include "SDK/Include/IGPUManualGFXTuning.h"
#include "SDK/Include/IGPUManualPowerTuning.h"
#include "SDK/Include/IGPUManualVRAMTuning.h"
#include "SDK/Include/IGPUPresetTuning.h"
#include "SDK/Include/IGPUTuning.h"
#include "SDK/Include/IGPUTuning1.h"
#include "SDK/Include/IPerformanceMonitoring.h"
#include "SDK/Include/ISmartAccessMemory.h"

#include <atomic>
#include <chrono>
#include <iostream>
#include <map>
#include <sstream>
#include <string>
#include <thread>

using namespace adlx;

static ADLXHelper g_help;
static IADLXGPUPtr g_gpu;
static IADLXGPUTuningServicesPtr g_tuning;
static IADLXPerformanceMonitoringServicesPtr g_perf;
static IADLX3DSettingsServicesPtr g_3d;

// ---------------------------------------------------------------- tiny JSON
struct Json {
    std::ostringstream s;
    bool first = true;
    Json() { s << "{"; }
    Json& sep() { if (!first) s << ","; first = false; return *this; }
    Json& kv(const char* k, const std::string& v) { sep(); s << "\"" << k << "\":\"" << esc(v) << "\""; return *this; }
    Json& kv(const char* k, const char* v) { return kv(k, std::string(v ? v : "")); }
    Json& kv(const char* k, double v) { sep(); s << "\"" << k << "\":" << v; return *this; }
    Json& kv(const char* k, int v) { sep(); s << "\"" << k << "\":" << v; return *this; }
    Json& kb(const char* k, bool v) { sep(); s << "\"" << k << "\":" << (v ? "true" : "false"); return *this; }
    Json& raw(const char* k, const std::string& v) { sep(); s << "\"" << k << "\":" << v; return *this; }
    Json& range(const char* k, const ADLX_IntRange& r) {
        std::ostringstream o; o << "[" << r.minValue << "," << r.maxValue << "]"; return raw(k, o.str());
    }
    std::string str() { return s.str() + "}"; }
    static std::string esc(const std::string& in) {
        std::string o; for (char c : in) { if (c == '"' || c == '\\') o += '\\'; o += c; } return o;
    }
};

static void emit(Json& j) { std::cout << j.str() << std::endl; }
static void err(const std::string& m, ADLX_RESULT r = ADLX_FAIL) {
    Json j; j.kb("ok", false).kv("error", m).kv("code", (int)r); emit(j);
}

using Args = std::map<std::string, std::string>;
static bool has(const Args& a, const char* k) { return a.find(k) != a.end(); }
static int geti(const Args& a, const char* k) { return std::stoi(a.at(k)); }

// Retry once after ResetToFactory when the driver demands it (ADLX_RESET_NEEDED).
template <typename F>
static ADLX_RESULT withReset(F f) {
    ADLX_RESULT r = f();
    if (r == ADLX_RESET_NEEDED && ADLX_SUCCEEDED(g_tuning->ResetToFactory(g_gpu))) r = f();
    return r;
}

// ---------------------------------------------------------------- init
static bool pickGpu() {
    IADLXGPUListPtr gpus;
    if (ADLX_FAILED(g_help.GetSystemServices()->GetGPUs(&gpus))) return false;
    for (adlx_uint i = 0; i < gpus->Size(); ++i) {
        IADLXGPUPtr g;
        if (ADLX_FAILED(gpus->At(i, &g))) continue;
        ADLX_GPU_TYPE t = GPUTYPE_UNDEFINED;
        g->Type(&t);
        if (t == GPUTYPE_DISCRETE) { g_gpu = g; return true; }   // the RX 6550M
    }
    return ADLX_SUCCEEDED(gpus->At(0, &g_gpu));
}

// ---------------------------------------------------------------- commands
static void cmdInfo() {
    Json j; j.kb("ok", true);
    const char* name = nullptr; g_gpu->Name(&name); j.kv("name", name);
    const char* dev = nullptr; g_gpu->DeviceId(&dev); j.kv("device_id", dev);
    adlx_uint vram = 0; g_gpu->TotalVRAM(&vram); j.kv("vram_mb", (int)vram);
    adlx_bool s = false;

    g_tuning->IsSupportedManualGFXTuning(g_gpu, &s); j.kb("manual_gfx", s);
    if (s) {
        IADLXInterfacePtr ifc; g_tuning->GetManualGFXTuning(g_gpu, &ifc);
        IADLXManualGraphicsTuning2Ptr g2(ifc);
        if (g2) {
            ADLX_IntRange r{};
            if (ADLX_SUCCEEDED(g2->GetGPUMinFrequencyRange(&r))) j.range("gfx_min_range", r);
            if (ADLX_SUCCEEDED(g2->GetGPUMaxFrequencyRange(&r))) j.range("gfx_max_range", r);
            if (ADLX_SUCCEEDED(g2->GetGPUVoltageRange(&r))) j.range("voltage_range", r);
            adlx_int v = 0;
            if (ADLX_SUCCEEDED(g2->GetGPUMinFrequency(&v))) j.kv("gfx_min", v);
            if (ADLX_SUCCEEDED(g2->GetGPUMaxFrequency(&v))) j.kv("gfx_max", v);
            if (ADLX_SUCCEEDED(g2->GetGPUVoltage(&v))) j.kv("voltage", v);
            IADLXManualGraphicsTuning2_1Ptr g21(g2);
            if (g21) {
                if (ADLX_SUCCEEDED(g21->GetGPUMaxFrequencyDefault(&v))) j.kv("gfx_max_default", v);
                if (ADLX_SUCCEEDED(g21->GetGPUVoltageDefault(&v))) j.kv("voltage_default", v);
            }
        }
    }
    g_tuning->IsSupportedManualVRAMTuning(g_gpu, &s); j.kb("manual_vram", s);
    if (s) {
        IADLXInterfacePtr ifc; g_tuning->GetManualVRAMTuning(g_gpu, &ifc);
        IADLXManualVRAMTuning2Ptr v2(ifc);
        ADLX_IntRange r{};
        if (v2 && ADLX_SUCCEEDED(v2->GetMaxVRAMFrequencyRange(&r))) j.range("vram_max_range", r);
    }
    g_tuning->IsSupportedManualPowerTuning(g_gpu, &s); j.kb("manual_power", s);
    if (s) {
        IADLXInterfacePtr ifc; g_tuning->GetManualPowerTuning(g_gpu, &ifc);
        IADLXManualPowerTuningPtr p(ifc);
        ADLX_IntRange r{};
        if (p && ADLX_SUCCEEDED(p->GetPowerLimitRange(&r))) j.range("power_pct_range", r);
        adlx_bool tdc = false;
        if (p && ADLX_SUCCEEDED(p->IsSupportedTDCLimit(&tdc)) && tdc && ADLX_SUCCEEDED(p->GetTDCLimitRange(&r)))
            j.range("tdc_pct_range", r);
    }
    g_tuning->IsSupportedPresetTuning(g_gpu, &s); j.kb("presets", s);
    g_tuning->IsSupportedAutoTuning(g_gpu, &s); j.kb("autotune", s);

    IADLXGPUTuningServices1Ptr t1(g_tuning);
    if (t1) {
        IADLXSmartAccessMemoryPtr sam;
        if (ADLX_SUCCEEDED(t1->GetSmartAccessMemory(g_gpu, &sam)) && sam) {
            adlx_bool sup = false, en = false;
            sam->IsSupported(&sup); sam->IsEnabled(&en);
            j.kb("sam_supported", sup).kb("sam_enabled", en);
        }
    }
    emit(j);
}

static void cmdMetrics() {
    Json j; j.kb("ok", true);
    IADLXGPUMetricsPtr m;
    if (ADLX_SUCCEEDED(g_perf->GetCurrentGPUMetrics(g_gpu, &m)) && m) {
        adlx_double d = 0; adlx_int i = 0;
        if (ADLX_SUCCEEDED(m->GPUUsage(&d))) j.kv("util_pct", d);
        if (ADLX_SUCCEEDED(m->GPUClockSpeed(&i))) j.kv("sclk_mhz", i);
        if (ADLX_SUCCEEDED(m->GPUVRAMClockSpeed(&i))) j.kv("mclk_mhz", i);
        if (ADLX_SUCCEEDED(m->GPUTemperature(&d))) j.kv("edge_c", d);
        if (ADLX_SUCCEEDED(m->GPUHotspotTemperature(&d))) j.kv("junction_c", d);
        if (ADLX_SUCCEEDED(m->GPUPower(&d))) j.kv("power_w", d);
        if (ADLX_SUCCEEDED(m->GPUTotalBoardPower(&d))) j.kv("board_power_w", d);
        if (ADLX_SUCCEEDED(m->GPUVRAM(&i))) j.kv("vram_used_mb", i);
        if (ADLX_SUCCEEDED(m->GPUVoltage(&i))) j.kv("voltage_mv", i);
    }
    adlx_uint vram = 0; if (ADLX_SUCCEEDED(g_gpu->TotalVRAM(&vram))) j.kv("vram_total_mb", (int)vram);
    IADLXFPSPtr fps;
    if (ADLX_SUCCEEDED(g_perf->GetCurrentFPS(&fps)) && fps) {
        adlx_int f = 0; if (ADLX_SUCCEEDED(fps->FPS(&f)) && f >= 0) j.kv("fps", f);
    }
    emit(j);
}

static void cmdGfx(const Args& a) {
    IADLXInterfacePtr ifc;
    ADLX_RESULT r = g_tuning->GetManualGFXTuning(g_gpu, &ifc);
    IADLXManualGraphicsTuning2Ptr g2(ifc);
    if (!g2) return err("manual GFX tuning (RDNA) not available", r);
    Json j; j.kb("ok", true);
    if (has(a, "min")) j.kv("min", (int)withReset([&] { return g2->SetGPUMinFrequency(geti(a, "min")); }));
    if (has(a, "max")) j.kv("max", (int)withReset([&] { return g2->SetGPUMaxFrequency(geti(a, "max")); }));
    if (has(a, "mv"))  j.kv("mv",  (int)withReset([&] { return g2->SetGPUVoltage(geti(a, "mv")); }));
    emit(j);
}

static void cmdVram(const Args& a) {
    IADLXInterfacePtr ifc;
    ADLX_RESULT r = g_tuning->GetManualVRAMTuning(g_gpu, &ifc);
    IADLXManualVRAMTuning2Ptr v2(ifc);
    if (!v2) return err("manual VRAM tuning not available", r);
    Json j; j.kb("ok", true);
    if (has(a, "max")) j.kv("max", (int)withReset([&] { return v2->SetMaxVRAMFrequency(geti(a, "max")); }));
    emit(j);
}

static void cmdPower(const Args& a) {
    IADLXInterfacePtr ifc;
    ADLX_RESULT r = g_tuning->GetManualPowerTuning(g_gpu, &ifc);
    IADLXManualPowerTuningPtr p(ifc);
    if (!p) return err("manual power tuning not available", r);
    Json j; j.kb("ok", true);
    if (has(a, "pct")) j.kv("pct", (int)withReset([&] { return p->SetPowerLimit(geti(a, "pct")); }));
    if (has(a, "tdc")) j.kv("tdc", (int)withReset([&] { return p->SetTDCLimit(geti(a, "tdc")); }));
    emit(j);
}

static void cmdPreset(const Args& a) {
    IADLXInterfacePtr ifc;
    ADLX_RESULT r = g_tuning->GetPresetTuning(g_gpu, &ifc);
    IADLXGPUPresetTuningPtr p(ifc);
    if (!p || !has(a, "name")) return err("preset tuning not available", r);
    const std::string n = a.at("name");
    if (n == "powersaver") r = p->SetPowerSaver();
    else if (n == "quiet") r = p->SetQuiet();
    else if (n == "balanced") r = p->SetBalanced();
    else if (n == "turbo") r = p->SetTurbo();
    else if (n == "rage") r = p->SetRage();
    else return err("unknown preset");
    Json j; j.kb("ok", ADLX_SUCCEEDED(r)).kv("code", (int)r); emit(j);
}

class AutoTuneListener : public IADLXGPUAutoTuningCompleteListener {
public:
    std::atomic<bool> done{false};
    adlx_bool ADLX_STD_CALL OnGPUAutoTuningComplete(IADLXGPUAutoTuningCompleteEvent*) override {
        done = true; return true;
    }
};

static void cmdAutotune(const Args& a) {
    IADLXInterfacePtr ifc;
    ADLX_RESULT r = g_tuning->GetAutoTuning(g_gpu, &ifc);
    IADLXGPUAutoTuningPtr t(ifc);
    if (!t) return err("auto tuning not available", r);
    AutoTuneListener l;
    const std::string mode = has(a, "mode") ? a.at("mode") : "undervolt";
    if (mode == "undervolt") r = t->StartUndervoltGPU(&l);
    else if (mode == "ocgpu") r = t->StartOverclockGPU(&l);
    else if (mode == "ocvram") r = t->StartOverclockVRAM(&l);
    else return err("unknown autotune mode");
    if (ADLX_FAILED(r)) return err("autotune start failed", r);
    for (int i = 0; i < 1800 && !l.done; ++i) std::this_thread::sleep_for(std::chrono::seconds(1));
    Json j; j.kb("ok", l.done.load()).kv("mode", mode); emit(j);
}

static void cmd3d(const Args& a) {
    Json j; j.kb("ok", true);
    auto flag = [&](const char* k) { return geti(a, k) != 0; };
    if (has(a, "antilag")) {
        IADLX3DAntiLagPtr x; if (ADLX_SUCCEEDED(g_3d->GetAntiLag(g_gpu, &x)) && x) j.kv("antilag", (int)x->SetEnabled(flag("antilag")));
    }
    if (has(a, "chill")) {
        IADLX3DChillPtr x;
        if (ADLX_SUCCEEDED(g_3d->GetChill(g_gpu, &x)) && x) {
            j.kv("chill", (int)x->SetEnabled(flag("chill")));
            if (has(a, "chill_min")) x->SetMinFPS(geti(a, "chill_min"));
            if (has(a, "chill_max")) x->SetMaxFPS(geti(a, "chill_max"));
        }
    }
    if (has(a, "boost")) {
        IADLX3DBoostPtr x;
        if (ADLX_SUCCEEDED(g_3d->GetBoost(g_gpu, &x)) && x) {
            j.kv("boost", (int)x->SetEnabled(flag("boost")));
            if (has(a, "boost_res")) x->SetResolution(geti(a, "boost_res"));
        }
    }
    if (has(a, "ris")) {
        IADLX3DImageSharpeningPtr x;
        if (ADLX_SUCCEEDED(g_3d->GetImageSharpening(g_gpu, &x)) && x) {
            j.kv("ris", (int)x->SetEnabled(flag("ris")));
            if (has(a, "ris_sharp")) x->SetSharpness(geti(a, "ris_sharp"));
        }
    }
    if (has(a, "frtc")) {
        IADLX3DFrameRateTargetControlPtr x;
        if (ADLX_SUCCEEDED(g_3d->GetFrameRateTargetControl(g_gpu, &x)) && x) {
            j.kv("frtc", (int)x->SetEnabled(flag("frtc")));
            if (has(a, "frtc_fps")) x->SetFPS(geti(a, "frtc_fps"));
        }
    }
    if (has(a, "rsr")) {   // Radeon Super Resolution: global, not per GPU
        IADLX3DRadeonSuperResolutionPtr x;
        if (ADLX_SUCCEEDED(g_3d->GetRadeonSuperResolution(&x)) && x) {
            j.kv("rsr", (int)x->SetEnabled(flag("rsr")));
            if (has(a, "rsr_sharp")) x->SetSharpness(geti(a, "rsr_sharp"));
        }
    }
    if (has(a, "afmf")) {  // AMD Fluid Motion Frames (RX 6000 supported since driver 24.1)
        IADLX3DSettingsServices1Ptr s1(g_3d);
        IADLX3DAMDFluidMotionFramesPtr x;
        if (s1 && ADLX_SUCCEEDED(s1->GetAMDFluidMotionFrames(&x)) && x) j.kv("afmf", (int)x->SetEnabled(flag("afmf")));
    }
    emit(j);
}

static void cmdSam() {
    IADLXGPUTuningServices1Ptr t1(g_tuning);
    IADLXSmartAccessMemoryPtr sam;
    if (!t1 || ADLX_FAILED(t1->GetSmartAccessMemory(g_gpu, &sam)) || !sam) return err("SAM not available");
    adlx_bool sup = false, en = false; sam->IsSupported(&sup); sam->IsEnabled(&en);
    Json j; j.kb("ok", true).kb("supported", sup).kb("enabled", en); emit(j);
}

static Args parseArgs(std::istringstream& in) {
    Args a; std::string tok;
    while (in >> tok) {
        auto p = tok.find('=');
        if (p != std::string::npos) a[tok.substr(0, p)] = tok.substr(p + 1);
    }
    return a;
}

static bool dispatch(const std::string& line) {
    std::istringstream in(line);
    std::string cmd; in >> cmd;
    Args a = parseArgs(in);
    try {
        if (cmd == "info") cmdInfo();
        else if (cmd == "metrics") cmdMetrics();
        else if (cmd == "gfx") cmdGfx(a);
        else if (cmd == "vram") cmdVram(a);
        else if (cmd == "power") cmdPower(a);
        else if (cmd == "preset") cmdPreset(a);
        else if (cmd == "autotune") cmdAutotune(a);
        else if (cmd == "3d") cmd3d(a);
        else if (cmd == "sam") cmdSam();
        else if (cmd == "reset") { Json j; j.kb("ok", ADLX_SUCCEEDED(g_tuning->ResetToFactory(g_gpu))); emit(j); }
        else if (cmd == "quit" || cmd == "exit") return false;
        else err("unknown command: " + cmd);
    } catch (const std::exception& e) {
        err(std::string("bad argument: ") + e.what());
    }
    return true;
}

int main(int argc, char** argv) {
    if (ADLX_FAILED(g_help.Initialize())) { err("ADLX init failed (AMD Software installed?)"); return 1; }
    IADLXSystem* sys = g_help.GetSystemServices();
    if (!pickGpu() || ADLX_FAILED(sys->GetGPUTuningServices(&g_tuning)) ||
        ADLX_FAILED(sys->GetPerformanceMonitoringServices(&g_perf))) {
        err("ADLX services unavailable"); g_help.Terminate(); return 1;
    }
    sys->Get3DSettingsServices(&g_3d);

    int rc = 0;
    if (argc >= 2 && std::string(argv[1]) == "serve") {
        std::string line;
        while (std::getline(std::cin, line)) {
            if (line.empty()) continue;
            if (!dispatch(line)) break;
        }
    } else {
        std::string line;
        for (int i = 1; i < argc; ++i) { if (i > 1) line += ' '; line += argv[i]; }
        dispatch(line.empty() ? "info" : line);
    }
    g_gpu = nullptr; g_tuning = nullptr; g_perf = nullptr; g_3d = nullptr;
    g_help.Terminate();
    return rc;
}
