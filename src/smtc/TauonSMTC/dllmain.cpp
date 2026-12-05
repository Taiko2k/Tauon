// SMTC module by Taiko2k

// This needs to be compiled by Visual Studio, mingw won't work apparently.
// Put the dll in tauons /lib folder

// Interesting references
//  - https://github.com/ValleyBell/vgmplay-libvgm/blob/master/mediactrl_WinSMTC.cpp
//  - https://searchfox.org/mozilla-central/source/widget/windows/WindowsSMTCProvider.cpp


#include "pch.h"
#include <windows.h>
#include <windows.media.h>
#include <Windows.Storage.h>
#include <Windows.Storage.Streams.h>
#include <systemmediatransportcontrolsinterop.h>
#include <Windows.Foundation.h>
#include <roapi.h>
#include <wrl/wrappers/corewrappers.h>
#include <wrl/client.h>
#include <stdio.h>
#include <iostream>
#include <string>
#include <wrl/event.h>



using namespace ABI::Windows::Foundation;
using namespace ABI::Windows::Media;
using namespace ABI::Windows::Storage::Streams;
using namespace ABI::Windows::Storage;
using namespace Microsoft::WRL;
using namespace Microsoft::WRL::Wrappers;


typedef ITypedEventHandler<SystemMediaTransportControls*, SystemMediaTransportControlsButtonPressedEventArgs*> SMTC_ButtonPressEvt_Callback;
//typedef ITypedEventHandler<SystemMediaTransportControls*, PlaybackPositionChangeRequestedEventArgs*> PlaybacPos_ChangeReqEvt_Callback;


void (*ext_button_callback)(int);

int OnButtonPressed(ISystemMediaTransportControls*, ISystemMediaTransportControlsButtonPressedEventArgs* pArgs){
    SystemMediaTransportControlsButton btn;
    HRESULT hRes = pArgs->get_Button(&btn);

    switch (btn)
    {
        case SystemMediaTransportControlsButton_Play:
            ext_button_callback(1);
            return 0;
        case SystemMediaTransportControlsButton_Pause:
            ext_button_callback(2);
            return 0;
        case SystemMediaTransportControlsButton_Next:
            ext_button_callback(3);
            return 0;
        case SystemMediaTransportControlsButton_Previous:
            ext_button_callback(4);
            return 0;
        case SystemMediaTransportControlsButton_Stop:
            ext_button_callback(5);
            return 0;
    }

    return 1;
}

static EventRegistrationToken mBtnPressEvt;
ComPtr<SMTC_ButtonPressEvt_Callback> cbBtnPressed = Callback<SMTC_ButtonPressEvt_Callback>(OnButtonPressed);

ComPtr<ISystemMediaTransportControls> smtc;
ComPtr<ISystemMediaTransportControlsInterop> smtcInterop;
ComPtr<ISystemMediaTransportControlsDisplayUpdater> displayUpdater;
ComPtr<IMusicDisplayProperties> musicProperties;
ComPtr<IRandomAccessStreamReferenceStatics> streamRefStatics;
ComPtr<IUriRuntimeClassFactory> uriFactory;
ComPtr<IStorageFileStatics> storageFileStatics;


HWND windowHandle;

extern "C" {
        __declspec(dllimport) int init(void *button_callback);
        int init(void *button_callback) {

            ext_button_callback = (void (*)(int))button_callback;

            WNDCLASS wnd{};
            wnd.lpszClassName = L"Tauon-SMTC";
            wnd.hInstance = nullptr;
            wnd.lpfnWndProc = DefWindowProc;
            RegisterClass(&wnd);

            windowHandle = CreateWindowExW(0, L"Tauon-SMTC", L"Tauon Music Box Control", 0,
                CW_USEDEFAULT, CW_USEDEFAULT, 0, 0, nullptr, nullptr, nullptr, nullptr);


            HRESULT hr;

            hr = Windows::Foundation::GetActivationFactory(
                HStringReference(RuntimeClass_Windows_Media_SystemMediaTransportControls).Get(), &smtcInterop);

            if (!SUCCEEDED(hr)){
                printf("SMTC: Get activation factory failed\n");
                return 1;
            }


            hr = smtcInterop->GetForWindow(windowHandle, IID_PPV_ARGS(&smtc));

            if (!SUCCEEDED(hr)){
                DWORD lasterror = GetLastError();
                printf("SMTC: GetForWindow failed\n");
                printf("Last error reported: %lu\n", lasterror);
                return 1;
            }


            hr = smtc->get_DisplayUpdater(&displayUpdater);
            if (!SUCCEEDED(hr)){
                printf("SMTC: get DisplayUpdater failed\n");
                return 1;
            }

            smtc->put_IsEnabled(true);
            smtc->put_IsPlayEnabled(true);
            smtc->put_IsPauseEnabled(true);
            smtc->put_IsNextEnabled(true);
            smtc->put_IsPreviousEnabled(true);
            smtc->put_IsStopEnabled(true);
            smtc->put_PlaybackStatus(MediaPlaybackStatus_Stopped);
            displayUpdater->put_Type(MediaPlaybackType_Music);
            displayUpdater->Update();


            hr = displayUpdater->get_MusicProperties(&musicProperties);
            if (!SUCCEEDED(hr)) {
                printf("Error: get music properties failed!\n");
                return 1;
            }

            hr = RoGetActivationFactory(
                HStringReference(RuntimeClass_Windows_Storage_Streams_RandomAccessStreamReference).Get(),
                IID_PPV_ARGS(&streamRefStatics));
            if (!SUCCEEDED(hr)) {
                printf("SMTC: RandomAccessStreamReference factory failed\n");
            }
            hr = RoGetActivationFactory(
                HStringReference(RuntimeClass_Windows_Foundation_Uri).Get(),
                IID_PPV_ARGS(&uriFactory));
            if (!SUCCEEDED(hr)) {
                printf("SMTC: Uri factory failed\n");
            }
            hr = RoGetActivationFactory(
                HStringReference(RuntimeClass_Windows_Storage_StorageFile).Get(),
                IID_PPV_ARGS(&storageFileStatics));
            if (!SUCCEEDED(hr)) {
                printf("SMTC: StorageFile factory failed\n");
            }

            HSTRING hString;
            hr = WindowsCreateString(L"Tauon Music Box", 15, &hString);
            musicProperties->put_Title(hString);

            displayUpdater->Update();

            HRESULT hRes = smtc->add_ButtonPressed(cbBtnPressed.Get(), &mBtnPressEvt);

            printf("Loaded SMTC\n");
            return 0;


    }

    __declspec(dllimport) void unload();
    void unload() {
        smtc->put_IsEnabled(false);
        smtc.Reset();
        displayUpdater.Reset();
        musicProperties.Reset();
        streamRefStatics.Reset();
        uriFactory.Reset();
        storageFileStatics.Reset();
        DestroyWindow(windowHandle);
        printf("Unloaded SMTC\n");
    }

    static std::wstring MakeFileUri(const wchar_t* path, int path_len) {
        int start = 0;
        if (path_len > 0 && path[0] == 0xFEFF) {
            start = 1;
        }
        int len = start;
        while (len < path_len && path[len] != L'\0') {
            len++;
        }

        std::wstring raw(path + start, path + len);
        std::wstring normalized = raw;
        for (wchar_t& c : normalized) {
            if (c == L'\\') {
                c = L'/';
            }
        }
        if (normalized.rfind(L"http://", 0) == 0 || normalized.rfind(L"https://", 0) == 0 || normalized.rfind(L"file://", 0) == 0) {
            return normalized;
        }

        std::wstring uri = L"file:///";
        const wchar_t* hex = L"0123456789ABCDEF";
        for (int i = start; i < len; i++) {
            wchar_t c = path[i];
            if (c == L'\\') {
                uri += L'/';
                continue;
            }
            if ((c >= L'A' && c <= L'Z') || (c >= L'a' && c <= L'z') ||
                (c >= L'0' && c <= L'9') ||
                c == L'-' || c == L'_' || c == L'.' || c == L'~' ||
                c == L'/' || c == L':' || c == L'@' ||
                c == L'!' || c == L'$' || c == L'&' || c == L'\'' ||
                c == L'(' || c == L')' || c == L'*' || c == L'+' ||
                c == L',' || c == L';' || c == L'=') {
                uri += c;
            } else {
                unsigned int codepoint = static_cast<unsigned int>(c);
                if (c >= 0xD800 && c <= 0xDBFF && i + 1 < len) {
                    wchar_t lo = path[i + 1];
                    if (lo >= 0xDC00 && lo <= 0xDFFF) {
                        codepoint = 0x10000 + (((static_cast<unsigned int>(c) - 0xD800) << 10) | (static_cast<unsigned int>(lo) - 0xDC00));
                        i++;
                    }
                }
                unsigned char utf8[4];
                int n = 0;
                if (codepoint < 0x80) {
                    utf8[n++] = static_cast<unsigned char>(codepoint);
                } else if (codepoint < 0x800) {
                    utf8[n++] = static_cast<unsigned char>(0xC0 | (codepoint >> 6));
                    utf8[n++] = static_cast<unsigned char>(0x80 | (codepoint & 0x3F));
                } else if (codepoint < 0x10000) {
                    utf8[n++] = static_cast<unsigned char>(0xE0 | (codepoint >> 12));
                    utf8[n++] = static_cast<unsigned char>(0x80 | ((codepoint >> 6) & 0x3F));
                    utf8[n++] = static_cast<unsigned char>(0x80 | (codepoint & 0x3F));
                } else {
                    utf8[n++] = static_cast<unsigned char>(0xF0 | (codepoint >> 18));
                    utf8[n++] = static_cast<unsigned char>(0x80 | ((codepoint >> 12) & 0x3F));
                    utf8[n++] = static_cast<unsigned char>(0x80 | ((codepoint >> 6) & 0x3F));
                    utf8[n++] = static_cast<unsigned char>(0x80 | (codepoint & 0x3F));
                }
                for (int j = 0; j < n; j++) {
                    uri += L'%';
                    uri += hex[(utf8[j] >> 4) & 0xF];
                    uri += hex[utf8[j] & 0xF];
                }
            }
        }
        return uri;
    }

    static void SetThumbnailFromPath(const wchar_t* thumb, int thumb_len) {
        if (!displayUpdater || !streamRefStatics || thumb_len <= 0 || thumb == nullptr) {
            if (displayUpdater) {
                displayUpdater->put_Thumbnail(nullptr);
            }
            return;
        }

        int start = 0;
        if (thumb[0] == 0xFEFF) {
            start = 1;
        }
        int len = start;
        while (len < thumb_len + 1 && thumb[len] != L'\0') {
            len++;
        }
        if (len <= start) {
            displayUpdater->put_Thumbnail(nullptr);
            return;
        }

        std::wstring path(thumb + start, thumb + len);
        std::wstring normalized = path;
        for (wchar_t& c : normalized) {
            if (c == L'\\') {
                c = L'/';
            }
        }

        HRESULT hr = S_OK;
        ComPtr<IRandomAccessStreamReference> streamRef;
        bool is_url = normalized.rfind(L"http://", 0) == 0 || normalized.rfind(L"https://", 0) == 0;

        if (!is_url && storageFileStatics) {
            HSTRING hPath;
            hr = WindowsCreateString(path.c_str(), static_cast<UINT32>(path.size()), &hPath);
            if (SUCCEEDED(hr)) {
                ComPtr<IAsyncOperation<StorageFile*>> op;
                hr = storageFileStatics->GetFileFromPathAsync(hPath, &op);
                WindowsDeleteString(hPath);
                if (SUCCEEDED(hr) && op) {
                    ComPtr<IAsyncInfo> info;
                    hr = op.As(&info);
                    if (SUCCEEDED(hr) && info) {
                        AsyncStatus status = AsyncStatus::Started;
                        for (int i = 0; i < 200 && SUCCEEDED(info->get_Status(&status)) && status == AsyncStatus::Started; i++) {
                            Sleep(10);
                        }
                        if (status == AsyncStatus::Completed) {
                            ComPtr<IStorageFile> file;
                            hr = op->GetResults(&file);
                            if (SUCCEEDED(hr) && file) {
                                streamRefStatics->CreateFromFile(file.Get(), &streamRef);
                            }
                        }
                    }
                }
            }
        }

        if (!streamRef && uriFactory) {
            std::wstring uriStr = MakeFileUri(thumb, thumb_len + 1);
            if (uriStr == L"file:///") {
                displayUpdater->put_Thumbnail(nullptr);
                return;
            }
            HSTRING hUri;
            hr = WindowsCreateString(uriStr.c_str(), static_cast<UINT32>(uriStr.size()), &hUri);
            if (SUCCEEDED(hr)) {
                ComPtr<IUriRuntimeClass> uri;
                hr = uriFactory->CreateUri(hUri, &uri);
                WindowsDeleteString(hUri);
                if (SUCCEEDED(hr)) {
                    streamRefStatics->CreateFromUri(uri.Get(), &streamRef);
                }
            }
        }

        if (streamRef) {
            hr = displayUpdater->put_Thumbnail(streamRef.Get());
            if (!SUCCEEDED(hr)) {
                printf("SMTC: Failed to set thumbnail\n");
            }
        } else {
            displayUpdater->put_Thumbnail(nullptr);
        }
    }

    __declspec(dllimport) void update(int state, wchar_t* title, int title_len, wchar_t* artist, int artist_len, wchar_t* thumb, int thumb_len);
    void update(int state, wchar_t* title, int title_len, wchar_t* artist, int artist_len, wchar_t* thumb, int thumb_len) {

        if (state == 0) smtc->put_PlaybackStatus(MediaPlaybackStatus_Stopped);
        if (state == 1) smtc->put_PlaybackStatus(MediaPlaybackStatus_Playing);
        if (state == 2) smtc->put_PlaybackStatus(MediaPlaybackStatus_Paused);

        HSTRING hString;
        HRESULT hr;

        hr = WindowsCreateString(title, title_len + 1, &hString);
        if (!SUCCEEDED(hr)) {
            DWORD lasterror = GetLastError();
            printf("Error: creat string properties\n");
            printf("Last error reported: %lu\n", lasterror);
            return;
        }
        musicProperties->put_Title(hString);
        WindowsDeleteString(hString);

        hr = WindowsCreateString(artist, artist_len + 1, &hString);
        if (!SUCCEEDED(hr)) {
            DWORD lasterror = GetLastError();
            printf("Error: creat string properties\n");
            printf("Last error reported: %lu\n", lasterror);
            return;
        }
        musicProperties->put_Artist(hString);
        WindowsDeleteString(hString);

        // todo: There is also put_AlbumArtist to implement

        SetThumbnailFromPath(thumb, thumb_len);


        displayUpdater->Update();

        return;
    }
}

