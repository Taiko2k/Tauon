// Windows media controls (SMTC) for Tauon, loaded through ctypes by t_main.
// CMakeLists.txt builds it as TauonSMTC.dll into the tauon package.

// Interesting references
//  - https://github.com/ValleyBell/vgmplay-libvgm/blob/master/mediactrl_WinSMTC.cpp
//  - https://searchfox.org/mozilla-central/source/widget/windows/WindowsSMTCProvider.cpp


#include <windows.h>
#include <windows.media.h>
#include <windows.storage.h>
#include <windows.storage.streams.h>
#include <systemmediatransportcontrolsinterop.h>
#include <windows.foundation.h>
#include <wrl/wrappers/corewrappers.h>
#include <wrl/client.h>
#include <stdio.h>
#include <atomic>
#include <functional>
#include <mutex>
#include <string>



using namespace ABI::Windows::Foundation;
using namespace ABI::Windows::Media;
using namespace ABI::Windows::Storage::Streams;
using namespace ABI::Windows::Storage;
using namespace Microsoft::WRL;
using namespace Microsoft::WRL::Wrappers;

#ifdef __MINGW32__
// MinGW's headers only forward declare this; GetFileFromPathAsync is its first method
namespace ABI { namespace Windows { namespace Storage {
    MIDL_INTERFACE("5984c710-daf2-43c8-8bb4-a4d3eacfd03f")
    IStorageFileStatics : public IInspectable {
    public:
        virtual HRESULT STDMETHODCALLTYPE GetFileFromPathAsync(
            HSTRING path, ABI::Windows::Foundation::IAsyncOperation<StorageFile*>** operation) = 0;
    };
} } }
__CRT_UUID_DECL(ABI::Windows::Storage::IStorageFileStatics, 0x5984c710, 0xdaf2, 0x43c8, 0x8b, 0xb4, 0xa4, 0xd3, 0xea, 0xcf, 0xd0, 0x3f)
#endif


// Agile two-argument WinRT handler; stands in for WRL's Callback, which MinGW lacks
template <typename Interface, typename A, typename B>
class AgileHandler final : public Interface, public IAgileObject {
public:
    explicit AgileHandler(std::function<HRESULT(A, B)> fn) : fn(std::move(fn)) {}

    HRESULT STDMETHODCALLTYPE QueryInterface(REFIID riid, void** out) override {
        if (out == nullptr) {
            return E_POINTER;
        }
        if (riid == __uuidof(IUnknown) || riid == __uuidof(Interface)) {
            *out = static_cast<Interface*>(this);
        } else if (riid == __uuidof(IAgileObject)) {
            *out = static_cast<IAgileObject*>(this);
        } else {
            *out = nullptr;
            return E_NOINTERFACE;
        }
        AddRef();
        return S_OK;
    }
    ULONG STDMETHODCALLTYPE AddRef() override {
        return ++refs;
    }
    ULONG STDMETHODCALLTYPE Release() override {
        ULONG left = --refs;
        if (left == 0) {
            delete this;
        }
        return left;
    }
    HRESULT STDMETHODCALLTYPE Invoke(A a, B b) override {
        return fn(a, b);
    }

private:
    std::atomic<ULONG> refs{1};
    std::function<HRESULT(A, B)> fn;
};

template <typename Interface, typename A, typename B>
ComPtr<Interface> MakeHandler(std::function<HRESULT(A, B)> fn) {
    ComPtr<Interface> handler;
    handler.Attach(new AgileHandler<Interface, A, B>(std::move(fn)));
    return handler;
}

typedef ITypedEventHandler<SystemMediaTransportControls*, SystemMediaTransportControlsButtonPressedEventArgs*> SMTC_ButtonPressEvt_Callback;
typedef IAsyncOperationCompletedHandler<StorageFile*> FileLoadedHandler;


void (*ext_button_callback)(int);

HRESULT OnButtonPressed(ISystemMediaTransportControls*, ISystemMediaTransportControlsButtonPressedEventArgs* pArgs){
    SystemMediaTransportControlsButton btn;
    if (!SUCCEEDED(pArgs->get_Button(&btn))) {
        return S_OK;
    }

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
        default:
            break;
    }

    return S_OK;
}

static EventRegistrationToken mBtnPressEvt;
ComPtr<SMTC_ButtonPressEvt_Callback> cbBtnPressed = MakeHandler<SMTC_ButtonPressEvt_Callback,
    ISystemMediaTransportControls*, ISystemMediaTransportControlsButtonPressedEventArgs*>(OnButtonPressed);

ComPtr<ISystemMediaTransportControls> smtc;
ComPtr<ISystemMediaTransportControlsInterop> smtcInterop;
ComPtr<ISystemMediaTransportControlsDisplayUpdater> displayUpdater;
ComPtr<IMusicDisplayProperties> musicProperties;
ComPtr<IRandomAccessStreamReferenceStatics> streamRefStatics;
ComPtr<IStorageFileStatics> storageFileStatics;

// Thumbnails finish loading on a thread pool thread, so the SMTC objects and
// thumbnail state are only touched under this lock
std::mutex smtcMutex;
std::wstring thumbPath;
unsigned int thumbGeneration = 0;


HWND windowHandle;

extern "C" {
        __declspec(dllexport) int init(void *button_callback);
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

            // Thumbnails are optional, so these failing doesn't fail init
            hr = Windows::Foundation::GetActivationFactory(
                HStringReference(RuntimeClass_Windows_Storage_Streams_RandomAccessStreamReference).Get(), &streamRefStatics);
            if (!SUCCEEDED(hr)) {
                printf("SMTC: RandomAccessStreamReference factory failed\n");
            }
            hr = Windows::Foundation::GetActivationFactory(
                HStringReference(RuntimeClass_Windows_Storage_StorageFile).Get(), &storageFileStatics);
            if (!SUCCEEDED(hr)) {
                printf("SMTC: StorageFile factory failed\n");
            }

            musicProperties->put_Title(HStringReference(L"Tauon Music Box").Get());

            displayUpdater->Update();

            if (!SUCCEEDED(smtc->add_ButtonPressed(cbBtnPressed.Get(), &mBtnPressEvt))) {
                printf("SMTC: Failed to listen for buttons\n");
            }

            printf("Loaded SMTC\n");
            return 0;


    }

    __declspec(dllexport) void unload();
    void unload() {
        std::lock_guard<std::mutex> lock(smtcMutex);
        thumbGeneration++;
        thumbPath.clear();
        if (smtc) {
            smtc->put_IsEnabled(false);
        }
        smtc.Reset();
        displayUpdater.Reset();
        musicProperties.Reset();
        streamRefStatics.Reset();
        storageFileStatics.Reset();
        DestroyWindow(windowHandle);
        printf("Unloaded SMTC\n");
    }

    // Python's utf-16 codec puts a BOM in front; lengths are UTF-16 units without it
    static std::wstring ToWString(const wchar_t* text, int len) {
        if (text == nullptr || len <= 0) {
            return std::wstring();
        }
        if (text[0] == 0xFEFF) {
            text++;
        }
        return std::wstring(text, len);
    }

    // Opens the image without waiting; a newer track's load supersedes this one
    static void LoadThumbnail(const ComPtr<IStorageFileStatics>& fileStatics, const std::wstring& path, unsigned int generation) {
        ComPtr<IAsyncOperation<StorageFile*>> op;
        HRESULT hr = E_FAIL;
        if (fileStatics) {
            hr = fileStatics->GetFileFromPathAsync(
                HStringReference(path.c_str(), static_cast<unsigned int>(path.size())).Get(), &op);
        }
        if (!SUCCEEDED(hr)) {
            printf("SMTC: Failed to open thumbnail\n");
            return;
        }

        auto handler = MakeHandler<FileLoadedHandler, IAsyncOperation<StorageFile*>*, AsyncStatus>(
            [generation](IAsyncOperation<StorageFile*>* operation, AsyncStatus status) -> HRESULT {
                ComPtr<IStorageFile> file;
                if (status != AsyncStatus::Completed || !SUCCEEDED(operation->GetResults(&file)) || !file) {
                    printf("SMTC: Failed to open thumbnail\n");
                    return S_OK;
                }

                std::lock_guard<std::mutex> lock(smtcMutex);
                if (generation != thumbGeneration || !displayUpdater || !streamRefStatics) {
                    return S_OK;
                }
                ComPtr<IRandomAccessStreamReference> streamRef;
                if (SUCCEEDED(streamRefStatics->CreateFromFile(file.Get(), &streamRef)) &&
                    SUCCEEDED(displayUpdater->put_Thumbnail(streamRef.Get()))) {
                    displayUpdater->Update();
                } else {
                    printf("SMTC: Failed to set thumbnail\n");
                }
                return S_OK;
            });

        // Not under the lock: an already finished operation runs the handler right here
        if (!handler || !SUCCEEDED(op->put_Completed(handler.Get()))) {
            printf("SMTC: Failed to wait for thumbnail\n");
        }
    }

    __declspec(dllexport) void update(int state, wchar_t* title, int title_len, wchar_t* artist, int artist_len, wchar_t* thumb, int thumb_len);
    void update(int state, wchar_t* title, int title_len, wchar_t* artist, int artist_len, wchar_t* thumb, int thumb_len) {
        std::wstring titleText = ToWString(title, title_len);
        std::wstring artistText = ToWString(artist, artist_len);
        std::wstring path = ToWString(thumb, thumb_len);
        bool loadThumb = false;
        unsigned int loadGeneration = 0;
        ComPtr<IStorageFileStatics> fileStatics;

        {
            std::lock_guard<std::mutex> lock(smtcMutex);
            if (!smtc) {
                return;
            }

            if (state == 0) smtc->put_PlaybackStatus(MediaPlaybackStatus_Stopped);
            if (state == 1) smtc->put_PlaybackStatus(MediaPlaybackStatus_Playing);
            if (state == 2) smtc->put_PlaybackStatus(MediaPlaybackStatus_Paused);

            musicProperties->put_Title(HStringReference(titleText.c_str(), static_cast<unsigned int>(titleText.size())).Get());
            musicProperties->put_Artist(HStringReference(artistText.c_str(), static_cast<unsigned int>(artistText.size())).Get());

            // todo: There is also put_AlbumArtist to implement

            // Play/pause updates resend the same path; keep the loaded image then
            if (path != thumbPath) {
                thumbPath = path;
                thumbGeneration++;
                displayUpdater->put_Thumbnail(nullptr);
                loadThumb = !path.empty();
                loadGeneration = thumbGeneration;
                fileStatics = storageFileStatics;
            }

            displayUpdater->Update();
        }

        if (loadThumb) {
            LoadThumbnail(fileStatics, path, loadGeneration);
        }
    }
}
