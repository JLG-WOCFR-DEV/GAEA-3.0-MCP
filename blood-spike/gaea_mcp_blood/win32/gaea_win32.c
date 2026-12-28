#include <windows.h>
#include <shlobj.h>
#include <shellapi.h>
#include <tlhelp32.h>
#include <winver.h>
#include <stdint.h>
#include <stddef.h>
#include <string.h>
#include <stdio.h>
#include <wctype.h>

static int utf8_to_wide(const uint8_t *src, size_t src_len, wchar_t *dst, int dst_cap) {
    if (!src || src_len == 0) {
        if (dst_cap > 0) dst[0] = L'\0';
        return 0;
    }
    int n = MultiByteToWideChar(CP_UTF8, 0, (const char *)src, (int)src_len, dst, dst_cap - 1);
    if (n <= 0) return -1;
    dst[n] = L'\0';
    return n;
}

static int64_t wide_to_utf8_buf(const wchar_t *src, uint8_t *out, size_t out_cap) {
    if (!src || !out || out_cap == 0) return 0;
    int need = WideCharToMultiByte(CP_UTF8, 0, src, -1, NULL, 0, NULL, NULL);
    if (need <= 1) return 0;
    if ((size_t)(need - 1) > out_cap) return -1;
    int written = WideCharToMultiByte(CP_UTF8, 0, src, -1, (char *)out, (int)out_cap, NULL, NULL);
    if (written <= 0) return -1;
    // Exclude trailing NUL if included
    if (written > 0 && out[written - 1] == 0) written -= 1;
    return (int64_t)written;
}

static void wcs_lower_copy(const wchar_t *src, wchar_t *dst, size_t cap) {
    size_t i = 0;
    while (src[i] && i + 1 < cap) {
        dst[i] = towlower(src[i]);
        i++;
    }
    dst[i] = L'\0';
}

// 1. User's Documents folder (follows OneDrive / Known Folder redirection)
int64_t gaea_win32_documents_dir(uint8_t *out, size_t out_cap) {
    PWSTR path = NULL;
    // FOLDERID_Documents {FDD39AD0-238F-46AF-ADB4-6C85480369C7}
    static const GUID kFolderDocuments = {
        0xFDD39AD0, 0x238F, 0x46AF,
        { 0xAD, 0xB4, 0x6C, 0x85, 0x48, 0x03, 0x69, 0xC7 }
    };
    HRESULT hr = SHGetKnownFolderPath(&kFolderDocuments, 0, NULL, &path);
    if (FAILED(hr) || !path) return -1;
    int64_t n = wide_to_utf8_buf(path, out, out_cap);
    CoTaskMemFree(path);
    return n;
}

// 2. Windows PE FileVersion ("3.0.0.3000")
int64_t gaea_win32_exe_version(const uint8_t *path_ptr, size_t path_len, uint8_t *out, size_t out_cap) {
    wchar_t wpath[4096];
    if (utf8_to_wide(path_ptr, path_len, wpath, 4096) <= 0) return 0;
    DWORD handle = 0;
    DWORD sz = GetFileVersionInfoSizeW(wpath, &handle);
    if (sz == 0 || sz > 1048576) return 0;
    uint8_t *buf = (uint8_t *)HeapAlloc(GetProcessHeap(), 0, sz);
    if (!buf) return 0;
    int64_t res = 0;
    if (GetFileVersionInfoW(wpath, 0, sz, buf)) {
        VS_FIXEDFILEINFO *ffi = NULL;
        UINT len = 0;
        if (VerQueryValueW(buf, L"\\", (LPVOID *)&ffi, &len) && ffi && len >= sizeof(VS_FIXEDFILEINFO)) {
            if (ffi->dwSignature == 0xFEEF04BD) {
                char tmp[64];
                int n = snprintf(
                    tmp, sizeof(tmp), "%u.%u.%u.%u",
                    (unsigned)(ffi->dwFileVersionMS >> 16),
                    (unsigned)(ffi->dwFileVersionMS & 0xFFFF),
                    (unsigned)(ffi->dwFileVersionLS >> 16),
                    (unsigned)(ffi->dwFileVersionLS & 0xFFFF)
                );
                if (n > 0 && (size_t)n <= out_cap) {
                    memcpy(out, tmp, (size_t)n);
                    res = (int64_t)n;
                }
            }
        }
    }
    HeapFree(GetProcessHeap(), 0, buf);
    return res;
}

// 3. Scan Windows Uninstall registry keys for Gaea / QuadSpinner install folders
static int query_reg_str(HKEY key, const wchar_t *name, wchar_t *buf, DWORD cap_chars) {
    DWORD type = 0;
    DWORD cb = cap_chars * sizeof(wchar_t);
    if (RegQueryValueExW(key, name, NULL, &type, (LPBYTE)buf, &cb) != ERROR_SUCCESS) {
        buf[0] = L'\0';
        return 0;
    }
    if (type != REG_SZ && type != REG_EXPAND_SZ) {
        buf[0] = L'\0';
        return 0;
    }
    buf[cap_chars - 1] = L'\0';
    return 1;
}

static size_t append_line_utf8(const wchar_t *line, uint8_t *out, size_t out_cap, size_t pos) {
    if (!line || !line[0]) return pos;
    uint8_t tmp[4096];
    int64_t n = wide_to_utf8_buf(line, tmp, sizeof(tmp));
    if (n <= 0) return pos;
    if (pos + (size_t)n + 1 > out_cap) return pos;
    memcpy(out + pos, tmp, (size_t)n);
    pos += (size_t)n;
    out[pos++] = '\n';
    return pos;
}

static void extract_exe_dir(const wchar_t *raw, wchar_t *dir_out, size_t cap) {
    dir_out[0] = L'\0';
    while (*raw == L' ' || *raw == L'\t') raw++;
    wchar_t tmp[1024];
    size_t i = 0;
    if (*raw == L'"') {
        raw++;
        while (*raw && *raw != L'"' && i + 1 < 1024) tmp[i++] = *raw++;
    } else {
        while (*raw && *raw != L',' && i + 1 < 1024) tmp[i++] = *raw++;
    }
    tmp[i] = L'\0';
    wchar_t low[1024];
    wcs_lower_copy(tmp, low, 1024);
    size_t len = wcslen(low);
    if (len < 4 || wcscmp(low + len - 4, L".exe") != 0) return;
    wchar_t *slash = wcsrchr(tmp, L'\\');
    if (!slash) slash = wcsrchr(tmp, L'/');
    if (!slash) return;
    size_t dlen = (size_t)(slash - tmp);
    if (dlen > 0 && dlen < cap) {
        memcpy(dir_out, tmp, dlen * sizeof(wchar_t));
        dir_out[dlen] = L'\0';
    }
}

int64_t gaea_win32_registry_gaea_folders(uint8_t *out, size_t out_cap) {
    struct { HKEY hive; REGSAM view; } views[3] = {
        { HKEY_LOCAL_MACHINE, KEY_READ | KEY_WOW64_64KEY },
        { HKEY_LOCAL_MACHINE, KEY_READ | KEY_WOW64_32KEY },
        { HKEY_CURRENT_USER,  KEY_READ },
    };
    const wchar_t *subkey = L"SOFTWARE\\Microsoft\\Windows\\CurrentVersion\\Uninstall";
    size_t pos = 0;

    for (int v = 0; v < 3; v++) {
        HKEY root = NULL;
        if (RegOpenKeyExW(views[v].hive, subkey, 0, views[v].view, &root) != ERROR_SUCCESS) continue;
        DWORD idx = 0;
        wchar_t key_name[256];
        for (;;) {
            DWORD klen = 256;
            LONG rc = RegEnumKeyExW(root, idx++, key_name, &klen, NULL, NULL, NULL, NULL);
            if (rc == ERROR_NO_MORE_ITEMS) break;
            if (rc != ERROR_SUCCESS) continue;
            HKEY item = NULL;
            if (RegOpenKeyExW(root, key_name, 0, views[v].view, &item) != ERROR_SUCCESS) continue;

            wchar_t dname[512], pub[512], loc[1024], icon[1024], uninst[1024];
            query_reg_str(item, L"DisplayName", dname, 512);
            query_reg_str(item, L"Publisher", pub, 512);
            wchar_t dlow[512], plow[512];
            wcs_lower_copy(dname, dlow, 512);
            wcs_lower_copy(pub, plow, 512);

            if (wcsstr(dlow, L"gaea") && (wcsstr(plow, L"quadspinner") || wcsstr(dlow, L"gaea 2") || wcsstr(dlow, L"gaea 3"))) {
                if (query_reg_str(item, L"InstallLocation", loc, 1024) && loc[0]) {
                    pos = append_line_utf8(loc, out, out_cap, pos);
                }
                if (query_reg_str(item, L"DisplayIcon", icon, 1024) && icon[0]) {
                    wchar_t dir[1024];
                    extract_exe_dir(icon, dir, 1024);
                    pos = append_line_utf8(dir, out, out_cap, pos);
                }
                if (query_reg_str(item, L"UninstallString", uninst, 1024) && uninst[0]) {
                    wchar_t dir[1024];
                    extract_exe_dir(uninst, dir, 1024);
                    pos = append_line_utf8(dir, out, out_cap, pos);
                }
            }
            RegCloseKey(item);
        }
        RegCloseKey(root);
    }
    return (int64_t)pos;
}

// 4. Power management: keep PC awake & unbiased awake clock (microseconds)
uint32_t gaea_win32_set_keep_awake(uint32_t enabled) {
    EXECUTION_STATE flags = enabled ? (ES_CONTINUOUS | ES_SYSTEM_REQUIRED) : ES_CONTINUOUS;
    return SetThreadExecutionState(flags) != 0 ? 1u : 0u;
}

uint64_t gaea_win32_awake_time_us(void) {
    ULONGLONG ticks = 0; // 100-ns units
    if (QueryUnbiasedInterruptTime(&ticks)) {
        return (uint64_t)(ticks / 10ULL);
    }
    return (uint64_t)GetTickCount64() * 1000ULL;
}

// 5. Process inspection & recursive process tree termination
uint32_t gaea_win32_count_processes_by_name(const uint8_t *name_ptr, size_t name_len) {
    wchar_t target[260], target_low[260];
    if (utf8_to_wide(name_ptr, name_len, target, 260) <= 0) return 0;
    wcs_lower_copy(target, target_low, 260);
    HANDLE snap = CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0);
    if (snap == INVALID_HANDLE_VALUE) return 0;
    PROCESSENTRY32W pe;
    pe.dwSize = sizeof(pe);
    uint32_t count = 0;
    if (Process32FirstW(snap, &pe)) {
        do {
            wchar_t cur_low[260];
            wcs_lower_copy(pe.szExeFile, cur_low, 260);
            if (wcscmp(cur_low, target_low) == 0) count++;
        } while (Process32NextW(snap, &pe));
    }
    CloseHandle(snap);
    return count;
}

uint32_t gaea_win32_kill_process_tree(uint32_t root_pid) {
    if (root_pid == 0) return 0;
    DWORD pids[256];
    DWORD parents[256];
    size_t n = 0;
    HANDLE snap = CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0);
    if (snap != INVALID_HANDLE_VALUE) {
        PROCESSENTRY32W pe;
        pe.dwSize = sizeof(pe);
        if (Process32FirstW(snap, &pe)) {
            do {
                if (n < 256) {
                    pids[n] = pe.th32ProcessID;
                    parents[n] = pe.th32ParentProcessID;
                    n++;
                }
            } while (Process32NextW(snap, &pe));
        }
        CloseHandle(snap);
    }
    // BFS from root_pid
    DWORD to_kill[256];
    size_t kcount = 0;
    to_kill[kcount++] = (DWORD)root_pid;
    for (size_t q = 0; q < kcount; q++) {
        DWORD cur = to_kill[q];
        for (size_t i = 0; i < n && kcount < 256; i++) {
            if (parents[i] == cur) {
                int seen = 0;
                for (size_t j = 0; j < kcount; j++) {
                    if (to_kill[j] == pids[i]) { seen = 1; break; }
                }
                if (!seen) to_kill[kcount++] = pids[i];
            }
        }
    }
    uint32_t killed = 0;
    // Kill children first, root last
    for (size_t idx = kcount; idx > 0; idx--) {
        HANDLE hp = OpenProcess(PROCESS_TERMINATE | SYNCHRONIZE, FALSE, to_kill[idx - 1]);
        if (hp) {
            if (TerminateProcess(hp, 1)) killed++;
            WaitForSingleObject(hp, 2000);
            CloseHandle(hp);
        }
    }
    return killed;
}

// 6. Visible window titles of Gaea.exe
typedef struct {
    DWORD pids[64];
    size_t pid_count;
    uint8_t *out;
    size_t cap;
    size_t pos;
} EnumCtx;

static BOOL CALLBACK enum_gaea_windows_cb(HWND hwnd, LPARAM lp) {
    EnumCtx *ctx = (EnumCtx *)lp;
    if (!IsWindowVisible(hwnd)) return TRUE;
    DWORD pid = 0;
    GetWindowThreadProcessId(hwnd, &pid);
    int matched = 0;
    for (size_t i = 0; i < ctx->pid_count; i++) {
        if (ctx->pids[i] == pid) { matched = 1; break; }
    }
    if (!matched) return TRUE;
    wchar_t title[512];
    int n = GetWindowTextW(hwnd, title, 512);
    if (n > 0) {
        ctx->pos = append_line_utf8(title, ctx->out, ctx->cap, ctx->pos);
    }
    return TRUE;
}

int64_t gaea_win32_gaea_window_titles(uint8_t *out, size_t out_cap) {
    EnumCtx ctx;
    memset(&ctx, 0, sizeof(ctx));
    ctx.out = out;
    ctx.cap = out_cap;
    HANDLE snap = CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0);
    if (snap == INVALID_HANDLE_VALUE) return 0;
    PROCESSENTRY32W pe;
    pe.dwSize = sizeof(pe);
    if (Process32FirstW(snap, &pe)) {
        do {
            wchar_t low[260];
            wcs_lower_copy(pe.szExeFile, low, 260);
            if (wcscmp(low, L"gaea.exe") == 0 && ctx.pid_count < 64) {
                ctx.pids[ctx.pid_count++] = pe.th32ProcessID;
            }
        } while (Process32NextW(snap, &pe));
    }
    CloseHandle(snap);
    if (ctx.pid_count == 0) return 0;
    EnumWindows(enum_gaea_windows_cb, (LPARAM)&ctx);
    return (int64_t)ctx.pos;
}

// 7. Shell open (file or folder)
uint32_t gaea_win32_shell_open(const uint8_t *path_ptr, size_t path_len) {
    wchar_t wpath[4096];
    if (utf8_to_wide(path_ptr, path_len, wpath, 4096) <= 0) return 0;
    INT_PTR rc = (INT_PTR)ShellExecuteW(NULL, L"open", wpath, NULL, NULL, SW_SHOWNORMAL);
    return rc > 32 ? 1u : 0u;
}
