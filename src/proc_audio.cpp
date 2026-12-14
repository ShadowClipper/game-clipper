// proc_audio.exe - tiny WASAPI helper for Game Clipper.
//   proc_audio.exe list                       -> prints mics / speakers (tab separated, UTF-8)
//   proc_audio.exe pid <pid> [include|exclude] -> sound of one app (and its children)
//   proc_audio.exe mic <device-id|default>     -> a microphone
//   proc_audio.exe loopback <device-id|default>-> everything playing on a speaker/headset
// Audio is written to stdout as raw PCM s16le, 48000 Hz, stereo.
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <initguid.h>
#include <mmdeviceapi.h>
#include <audioclient.h>
#include <propsys.h>
#include <io.h>
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

typedef enum { ACT_DEFAULT = 0, ACT_PROCESS_LOOPBACK = 1 } ACT_TYPE;
typedef enum { PLM_INCLUDE = 0, PLM_EXCLUDE = 1 } PL_MODE;
typedef struct { DWORD TargetProcessId; PL_MODE ProcessLoopbackMode; } PL_PARAMS;
typedef struct { ACT_TYPE ActivationType; PL_PARAMS ProcessLoopbackParams; } ACT_PARAMS;

static const IID IID_Op = {0x72A22D78, 0xCDE4, 0x431D, {0xB8, 0xCC, 0x84, 0x3A, 0x71, 0x19, 0x9B, 0x6D}};
static const IID IID_Handler = {0x41D949AB, 0x9862, 0x444A, {0x80, 0xF6, 0xC2, 0x61, 0x33, 0x4D, 0xA5, 0xEB}};
static const IID IID_Agile = {0x94ea2b94, 0xe9cc, 0x49e0, {0xc0, 0xff, 0xee, 0x64, 0xca, 0x8f, 0x5b, 0x90}};
static const IID IID_AC = {0x1CB9AD4C, 0xDBFA, 0x4c32, {0xB1, 0x78, 0xC2, 0xF5, 0x68, 0xA7, 0x03, 0xB2}};
static const IID IID_ACC = {0xC8ADBD64, 0xE71E, 0x48a0, {0xA4, 0xDE, 0x18, 0x5C, 0x39, 0x5C, 0xD3, 0x17}};
static const CLSID CLSID_Enum = {0xBCDE0395, 0xE52F, 0x467C, {0x8E, 0x3D, 0xC4, 0x57, 0x92, 0x91, 0x69, 0x2E}};
static const IID IID_Enum = {0xA95664D2, 0x9614, 0x4F35, {0xA7, 0x46, 0xDE, 0x8D, 0xB6, 0x36, 0x17, 0xE6}};
static const PROPERTYKEY PK_FriendlyName = {{0xa45c254e, 0xdf1c, 0x4efd, {0x80, 0x20, 0x67, 0xd1, 0x46, 0xa8, 0x50, 0xe0}}, 14};

struct IOp : public IUnknown {
    virtual HRESULT STDMETHODCALLTYPE GetActivateResult(HRESULT *hr, IUnknown **iface) = 0;
};
struct IHandler : public IUnknown {
    virtual HRESULT STDMETHODCALLTYPE ActivateCompleted(IOp *op) = 0;
};

class Handler : public IHandler {
    LONG ref = 1;
public:
    HANDLE done = CreateEventW(NULL, TRUE, FALSE, NULL);
    HRESULT hr = E_FAIL;
    IAudioClient *client = NULL;
    HRESULT STDMETHODCALLTYPE QueryInterface(REFIID riid, void **ppv) override {
        if (IsEqualIID(riid, IID_IUnknown) || IsEqualIID(riid, IID_Handler) || IsEqualIID(riid, IID_Agile)) {
            *ppv = this; AddRef(); return S_OK;
        }
        *ppv = NULL; return E_NOINTERFACE;
    }
    ULONG STDMETHODCALLTYPE AddRef() override { return InterlockedIncrement(&ref); }
    ULONG STDMETHODCALLTYPE Release() override { return InterlockedDecrement(&ref); }
    HRESULT STDMETHODCALLTYPE ActivateCompleted(IOp *op) override {
        HRESULT hrAct = E_FAIL; IUnknown *unk = NULL;
        HRESULT h = op->GetActivateResult(&hrAct, &unk);
        if (SUCCEEDED(h) && SUCCEEDED(hrAct) && unk) {
            hr = unk->QueryInterface(IID_AC, (void **)&client);
            unk->Release();
        } else {
            hr = FAILED(h) ? h : hrAct;
        }
        SetEvent(done);
        return S_OK;
    }
};

typedef HRESULT (WINAPI *ActivateFn)(LPCWSTR, REFIID, PROPVARIANT *, IHandler *, IOp **);

static void die(const char *what, HRESULT hr) {
    fprintf(stderr, "proc_audio: %s failed (0x%08lx)\n", what, (unsigned long)hr);
    fflush(stderr);
    exit(1);
}

static void print_utf8(const wchar_t *w) {
    char buf[1024];
    int n = WideCharToMultiByte(CP_UTF8, 0, w, -1, buf, sizeof(buf), NULL, NULL);
    if (n > 0) fputs(buf, stdout);
}

static wchar_t *widen(const char *s) {
    int n = MultiByteToWideChar(CP_UTF8, 0, s, -1, NULL, 0);
    wchar_t *w = (wchar_t *)calloc(n + 1, sizeof(wchar_t));
    MultiByteToWideChar(CP_UTF8, 0, s, -1, w, n);
    return w;
}

static IMMDeviceEnumerator *enumerator() {
    IMMDeviceEnumerator *en = NULL;
    HRESULT hr = CoCreateInstance(CLSID_Enum, NULL, CLSCTX_ALL, IID_Enum, (void **)&en);
    if (FAILED(hr)) die("device enumerator", hr);
    return en;
}

static void list_devices() {
    IMMDeviceEnumerator *en = enumerator();
    const char *tags[2] = {"spk", "mic"};
    EDataFlow flows[2] = {eRender, eCapture};
    for (int f = 0; f < 2; f++) {
        IMMDevice *def = NULL;
        LPWSTR defId = NULL;
        if (SUCCEEDED(en->GetDefaultAudioEndpoint(flows[f], eConsole, &def)) && def) def->GetId(&defId);
        IMMDeviceCollection *col = NULL;
        if (FAILED(en->EnumAudioEndpoints(flows[f], DEVICE_STATE_ACTIVE, &col))) continue;
        UINT count = 0;
        col->GetCount(&count);
        for (UINT i = 0; i < count; i++) {
            IMMDevice *dev = NULL;
            if (FAILED(col->Item(i, &dev))) continue;
            LPWSTR id = NULL;
            dev->GetId(&id);
            IPropertyStore *ps = NULL;
            PROPVARIANT pv;
            PropVariantInit(&pv);
            const wchar_t *name = L"Unknown device";
            if (SUCCEEDED(dev->OpenPropertyStore(STGM_READ, &ps)) &&
                SUCCEEDED(ps->GetValue(PK_FriendlyName, &pv)) && pv.vt == VT_LPWSTR)
                name = pv.pwszVal;
            bool isDef = defId && id && wcscmp(defId, id) == 0;
            fputs(tags[f], stdout); fputs("\t", stdout);
            fputs(isDef ? "1" : "0", stdout); fputs("\t", stdout);
            print_utf8(id ? id : L""); fputs("\t", stdout);
            print_utf8(name); fputs("\n", stdout);
            PropVariantClear(&pv);
            if (ps) ps->Release();
            CoTaskMemFree(id);
            dev->Release();
        }
        col->Release();
        if (defId) CoTaskMemFree(defId);
        if (def) def->Release();
    }
    fflush(stdout);
}

static IAudioClient *activate_process(DWORD pid, bool exclude) {
    HMODULE mod = LoadLibraryW(L"Mmdevapi.dll");
    ActivateFn activate = mod ? (ActivateFn)GetProcAddress(mod, "ActivateAudioInterfaceAsync") : NULL;
    if (!activate) die("loading ActivateAudioInterfaceAsync (needs Windows 10 2004+)", E_NOTIMPL);
    static ACT_PARAMS params = {};
    params.ActivationType = ACT_PROCESS_LOOPBACK;
    params.ProcessLoopbackParams.TargetProcessId = pid;
    params.ProcessLoopbackParams.ProcessLoopbackMode = exclude ? PLM_EXCLUDE : PLM_INCLUDE;
    PROPVARIANT pv = {};
    pv.vt = VT_BLOB;
    pv.blob.cbSize = sizeof(params);
    pv.blob.pBlobData = (BYTE *)&params;
    Handler *h = new Handler();
    IOp *op = NULL;
    HRESULT hr = activate(L"VAD\\Process_Loopback", IID_AC, &pv, h, &op);
    if (FAILED(hr)) die("ActivateAudioInterfaceAsync", hr);
    WaitForSingleObject(h->done, 10000);
    if (FAILED(h->hr) || !h->client) die("app audio activation", h->hr);
    return h->client;
}

static IAudioClient *activate_device(const char *idArg, EDataFlow flow) {
    IMMDeviceEnumerator *en = enumerator();
    IMMDevice *dev = NULL;
    HRESULT hr;
    if (!idArg || !*idArg || strcmp(idArg, "default") == 0)
        hr = en->GetDefaultAudioEndpoint(flow, eConsole, &dev);
    else
        hr = en->GetDevice(widen(idArg), &dev);
    if (FAILED(hr) || !dev) die("opening the audio device", hr);
    IAudioClient *client = NULL;
    hr = dev->Activate(IID_AC, CLSCTX_ALL, NULL, (void **)&client);
    if (FAILED(hr)) die("activating the audio device", hr);
    return client;
}

static int stream(IAudioClient *client, DWORD extraFlags) {
    WAVEFORMATEX wf = {};
    wf.wFormatTag = WAVE_FORMAT_PCM;
    wf.nChannels = 2;
    wf.nSamplesPerSec = 48000;
    wf.wBitsPerSample = 16;
    wf.nBlockAlign = 4;
    wf.nAvgBytesPerSec = 48000 * 4;
    HRESULT hr = client->Initialize(AUDCLNT_SHAREMODE_SHARED,
                                    extraFlags | AUDCLNT_STREAMFLAGS_EVENTCALLBACK |
                                        AUDCLNT_STREAMFLAGS_AUTOCONVERTPCM |
                                        AUDCLNT_STREAMFLAGS_SRC_DEFAULT_QUALITY,
                                    200000, 0, &wf, NULL);
    if (FAILED(hr)) die("Initialize", hr);
    HANDLE ev = CreateEventW(NULL, FALSE, FALSE, NULL);
    hr = client->SetEventHandle(ev);
    if (FAILED(hr)) die("SetEventHandle", hr);
    IAudioCaptureClient *cap = NULL;
    hr = client->GetService(IID_ACC, (void **)&cap);
    if (FAILED(hr)) die("GetService", hr);
    hr = client->Start();
    if (FAILED(hr)) die("Start", hr);
    fprintf(stderr, "proc_audio: capturing\n");
    fflush(stderr);
    static BYTE zeros[48000 * 4];
    for (;;) {
        WaitForSingleObject(ev, 200);
        UINT32 packet = 0;
        while (SUCCEEDED(hr = cap->GetNextPacketSize(&packet)) && packet > 0) {
            BYTE *data; UINT32 frames; DWORD flags;
            hr = cap->GetBuffer(&data, &frames, &flags, NULL, NULL);
            if (FAILED(hr)) die("GetBuffer", hr);
            size_t bytes = (size_t)frames * 4;
            const BYTE *src = (flags & AUDCLNT_BUFFERFLAGS_SILENT) ? zeros : data;
            while (bytes > 0) {
                size_t chunk = bytes > sizeof(zeros) ? sizeof(zeros) : bytes;
                if (fwrite(src, 1, chunk, stdout) != chunk) return 0;   // reader closed
                if (src != zeros) src += chunk;
                bytes -= chunk;
            }
            cap->ReleaseBuffer(frames);
        }
        if (FAILED(hr)) die("device lost", hr);   // e.g. headset unplugged
        fflush(stdout);
    }
}

int main(int argc, char **argv) {
    if (argc < 2) {
        fprintf(stderr, "usage: proc_audio list | pid <pid> [include|exclude] | mic <id|default> | loopback <id|default>\n");
        return 2;
    }
    _setmode(_fileno(stdout), _O_BINARY);
    HRESULT hr = CoInitializeEx(NULL, COINIT_MULTITHREADED);
    if (FAILED(hr)) die("CoInitializeEx", hr);
    const char *mode = argv[1];
    if (strcmp(mode, "list") == 0) { list_devices(); return 0; }
    if (strcmp(mode, "mic") == 0)
        return stream(activate_device(argc > 2 ? argv[2] : "default", eCapture), 0);
    if (strcmp(mode, "loopback") == 0)
        return stream(activate_device(argc > 2 ? argv[2] : "default", eRender), AUDCLNT_STREAMFLAGS_LOOPBACK);
    int a = 1;
    if (strcmp(mode, "pid") == 0) a = 2;
    if (argc <= a) die("missing pid", E_INVALIDARG);
    DWORD pid = (DWORD)strtoul(argv[a], NULL, 10);
    bool exclude = argc > a + 1 && strcmp(argv[a + 1], "exclude") == 0;
    return stream(activate_process(pid, exclude), AUDCLNT_STREAMFLAGS_LOOPBACK);
}
