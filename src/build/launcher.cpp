// Game Clipper.exe - one-file launcher.
// The whole app (Python code, UI toolkit, audio helper, icon) is appended to the end of this
// exe. On launch it is written to %LOCALAPPDATA%\GameClipper\GameClipper.pyz and started with
// the installed Python (pythonw, no console window).
#define WIN32_LEAN_AND_MEAN
#define UNICODE
#define _UNICODE
#include <windows.h>
#include <shellapi.h>
#include <stdio.h>
#include <stdint.h>
#include <string.h>
#include <wchar.h>

static const char MAGIC[8] = {'G', 'C', 'P', 'A', 'Y', 'L', 'D', '2'};

static void fail(const wchar_t *msg) {
    MessageBoxW(NULL, msg, L"Game Clipper", MB_ICONERROR | MB_OK);
}

static bool exists(const wchar_t *p) {
    DWORD a = GetFileAttributesW(p);
    return a != INVALID_FILE_ATTRIBUTES && !(a & FILE_ATTRIBUTE_DIRECTORY);
}

static bool read_payload(const wchar_t *self, char **data, uint64_t *size) {
    HANDLE f = CreateFileW(self, GENERIC_READ, FILE_SHARE_READ, NULL, OPEN_EXISTING, 0, NULL);
    if (f == INVALID_HANDLE_VALUE) return false;
    LARGE_INTEGER total;
    GetFileSizeEx(f, &total);
    if (total.QuadPart < 16) { CloseHandle(f); return false; }
    LARGE_INTEGER pos;
    pos.QuadPart = total.QuadPart - 16;
    SetFilePointerEx(f, pos, NULL, FILE_BEGIN);
    char tail[16];
    DWORD got = 0;
    ReadFile(f, tail, 16, &got, NULL);
    if (got != 16 || memcmp(tail, MAGIC, 8) != 0) { CloseHandle(f); return false; }
    uint64_t n;
    memcpy(&n, tail + 8, 8);
    if (n == 0 || n > (uint64_t)total.QuadPart - 16) { CloseHandle(f); return false; }
    pos.QuadPart = total.QuadPart - 16 - (LONGLONG)n;
    SetFilePointerEx(f, pos, NULL, FILE_BEGIN);
    char *buf = (char *)malloc((size_t)n);
    uint64_t off = 0;
    while (off < n) {
        DWORD chunk = (DWORD)((n - off) > (1u << 20) ? (1u << 20) : (n - off));
        if (!ReadFile(f, buf + off, chunk, &got, NULL) || got == 0) break;
        off += got;
    }
    CloseHandle(f);
    if (off != n) { free(buf); return false; }
    *data = buf;
    *size = n;
    return true;
}

static bool same_file(const wchar_t *path, const char *data, uint64_t size) {
    HANDLE f = CreateFileW(path, GENERIC_READ, FILE_SHARE_READ, NULL, OPEN_EXISTING, 0, NULL);
    if (f == INVALID_HANDLE_VALUE) return false;
    LARGE_INTEGER s;
    GetFileSizeEx(f, &s);
    bool same = (uint64_t)s.QuadPart == size;
    if (same) {
        char *buf = (char *)malloc((size_t)size);
        DWORD got = 0;
        uint64_t off = 0;
        while (off < size && ReadFile(f, buf + off, (DWORD)((size - off) > (1u << 20) ? (1u << 20) : (size - off)), &got, NULL) && got)
            off += got;
        same = off == size && memcmp(buf, data, (size_t)size) == 0;
        free(buf);
    }
    CloseHandle(f);
    return same;
}

static bool write_file(const wchar_t *path, const char *data, uint64_t size) {
    wchar_t tmp[MAX_PATH * 2];
    swprintf(tmp, MAX_PATH * 2, L"%ls.new", path);
    HANDLE f = CreateFileW(tmp, GENERIC_WRITE, 0, NULL, CREATE_ALWAYS, FILE_ATTRIBUTE_NORMAL, NULL);
    if (f == INVALID_HANDLE_VALUE) return false;
    uint64_t off = 0;
    DWORD put = 0;
    while (off < size) {
        DWORD chunk = (DWORD)((size - off) > (1u << 20) ? (1u << 20) : (size - off));
        if (!WriteFile(f, data + off, chunk, &put, NULL)) { CloseHandle(f); return false; }
        off += put;
    }
    CloseHandle(f);
    return MoveFileExW(tmp, path, MOVEFILE_REPLACE_EXISTING) != 0;
}

// Find a windowless Python. Returns true and fills exe + extra args.
static bool find_python(wchar_t *exe, size_t n, const wchar_t **extra) {
    wchar_t buf[MAX_PATH];
    wchar_t la[MAX_PATH] = L"";
    GetEnvironmentVariableW(L"LOCALAPPDATA", la, MAX_PATH);
    // 1) the py launcher (picks the newest installed Python 3)
    const wchar_t *launchers[] = {L"%ls\\Programs\\Python\\Launcher\\pyw.exe", L"C:\\Windows\\pyw.exe"};
    for (int i = 0; i < 2; i++) {
        swprintf(buf, MAX_PATH, launchers[i], la);
        if (exists(buf)) { wcsncpy(exe, buf, n); *extra = L"-3"; return true; }
    }
    if (SearchPathW(NULL, L"pyw.exe", NULL, MAX_PATH, buf, NULL) && !wcsstr(buf, L"WindowsApps")) {
        wcsncpy(exe, buf, n); *extra = L"-3"; return true;
    }
    // 2) a normal per-user / all-users install
    wchar_t dirs[2][MAX_PATH];
    swprintf(dirs[0], MAX_PATH, L"%ls\\Programs\\Python", la);
    wcsncpy(dirs[1], L"C:\\Program Files", MAX_PATH);
    for (int r = 0; r < 2; r++) {
        wchar_t pattern[MAX_PATH];
        swprintf(pattern, MAX_PATH, L"%ls\\Python3*", dirs[r]);
        const wchar_t *dir = dirs[r];
        WIN32_FIND_DATAW fd;
        HANDLE h = FindFirstFileW(pattern, &fd);
        wchar_t best[MAX_PATH] = L"";
        if (h != INVALID_HANDLE_VALUE) {
            do {
                wchar_t cand[MAX_PATH];
                swprintf(cand, MAX_PATH, L"%ls\\%ls\\pythonw.exe", dir, fd.cFileName);
                if (exists(cand) && wcscmp(cand, best) > 0) wcsncpy(best, cand, MAX_PATH);
            } while (FindNextFileW(h, &fd));
            FindClose(h);
        }
        if (best[0]) { wcsncpy(exe, best, n); *extra = L""; return true; }
    }
    // 3) whatever is on PATH (Microsoft Store Python last)
    if (SearchPathW(NULL, L"pythonw.exe", NULL, MAX_PATH, buf, NULL)) {
        wcsncpy(exe, buf, n); *extra = L""; return true;
    }
    return false;
}

int WINAPI wWinMain(HINSTANCE, HINSTANCE, PWSTR, int) {
    wchar_t self[MAX_PATH * 2];
    GetModuleFileNameW(NULL, self, MAX_PATH * 2);
    char *data = NULL;
    uint64_t size = 0;
    if (!read_payload(self, &data, &size)) {
        fail(L"This copy of Game Clipper.exe is damaged. Please download it again.");
        return 1;
    }
    wchar_t la[MAX_PATH] = L"";
    if (!GetEnvironmentVariableW(L"LOCALAPPDATA", la, MAX_PATH)) {
        fail(L"Could not find your AppData folder.");
        return 1;
    }
    wchar_t dir[MAX_PATH * 2], pyz[MAX_PATH * 2];
    swprintf(dir, MAX_PATH * 2, L"%ls\\GameClipper", la);
    CreateDirectoryW(dir, NULL);
    swprintf(pyz, MAX_PATH * 2, L"%ls\\GameClipper.pyz", dir);
    if (!same_file(pyz, data, size) && !write_file(pyz, data, size)) {
        // maybe an older copy is running - it will still start
        if (!exists(pyz)) {
            fail(L"Could not unpack Game Clipper into your AppData folder.");
            return 1;
        }
    }
    free(data);

    wchar_t py[MAX_PATH];
    const wchar_t *extra = L"";
    if (!find_python(py, MAX_PATH, &extra)) {
        int r = MessageBoxW(NULL,
            L"Game Clipper needs Python (free, from python.org) to run, and it isn't installed.\n\n"
            L"Install it now? A window will open and do it for you - when it says it's done, "
            L"open Game Clipper again.",
            L"Game Clipper", MB_ICONQUESTION | MB_YESNO);
        if (r == IDYES) {
            ShellExecuteW(NULL, L"open", L"cmd.exe",
                L"/c title Installing Python for Game Clipper & winget install -e --id Python.Python.3.12 "
                L"--accept-package-agreements --accept-source-agreements & echo. & "
                L"echo Done - you can open Game Clipper now. & pause",
                NULL, SW_SHOWNORMAL);
        }
        return 0;
    }
    // tell the app where this exe lives, so it can use a bundled ffmpeg\ffmpeg.exe next to it
    wchar_t home[MAX_PATH * 2];
    wcsncpy(home, self, MAX_PATH * 2);
    wchar_t *slash = wcsrchr(home, L'\\');
    if (slash) *slash = 0;
    SetEnvironmentVariableW(L"GAMECLIPPER_HOME", home);
    wchar_t cmd[MAX_PATH * 6];
    swprintf(cmd, MAX_PATH * 6, L"\"%ls\" %ls \"%ls\"", py, extra, pyz);
    STARTUPINFOW si = {};
    si.cb = sizeof(si);
    PROCESS_INFORMATION pi = {};
    if (!CreateProcessW(NULL, cmd, NULL, NULL, FALSE, 0, NULL, dir, &si, &pi)) {
        wchar_t msg[MAX_PATH * 3];
        swprintf(msg, MAX_PATH * 3, L"Could not start Python:\n%ls", py);
        fail(msg);
        return 1;
    }
    CloseHandle(pi.hThread);
    CloseHandle(pi.hProcess);
    return 0;
}
