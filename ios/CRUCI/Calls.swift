import Foundation
import AVFoundation
import CallKit
import PushKit
import UIKit
import Combine

@MainActor
final class Calls: NSObject, ObservableObject, CXProviderDelegate, PKPushRegistryDelegate {
    static let shared = Calls()
    @Published var signedIn = Cloud.token != nil
    @Published var phase = "Ready"
    @Published var busy = false
    @Published var ringing = false
    @Published var muted = false
    @Published var transcript = ""
    @Published var guidance = ""
    @Published var nativeReady = false
    @Published var signingIn = false
    private let provider: CXProvider
    private let control = CXCallController()
    private let voice = Voice()
    private var registry: PKPushRegistry?
    private var voipToken: String?
    private var current: UUID?
    private var incomingID: String?
    private var foreground = false
    private var events: URLSessionWebSocketTask?
    private var live: URLSessionWebSocketTask?
    private var activated = false
    private var ready = false
    private var pending = 0
    private var timeout: Task<Void,Never>?
    private let handle = CXHandle(type:.generic, value:"CRUCI")

    override private init() {
        let config = CXProviderConfiguration(localizedName:"CRUCI")
        config.maximumCallGroups = 1
        config.maximumCallsPerCallGroup = 1
        config.supportsVideo = false
        config.supportedHandleTypes = [.generic]
        config.includesCallsInRecents = false
        provider = CXProvider(configuration:config)
        super.init()
        provider.setDelegate(self, queue:.main)
        voice.transmit = { [weak self] data in self?.send(data) }
    }

    func launch() {
        #if VOIP
        if registry == nil {
            let reg = PKPushRegistry(queue:.main)
            registry = reg
            reg.delegate = self
            reg.desiredPushTypes = [.voIP]
        }
        #else
        guidance = "Free build · Keep CRUCI open for incoming calls."
        #endif
    }

    func setForeground(_ value: Bool) {
        foreground = value
        if value && signedIn {
            watch()
            if !nativeReady { registerPhone() }
        } else if !value && !busy {
            events?.cancel(with:.goingAway, reason:nil)
            events = nil
        }
    }

    func signIn(_ pin:String) async {
        guard !signingIn, !pin.isEmpty else { return }
        signingIn = true
        phase = "Connecting to CRUCI…"
        defer { signingIn = false }
        do {
            let result = try await Cloud.request("/api/auth/login", method:"POST", body:["pin":pin])
            guard let token = result["token"] as? String else { throw Cloud.Failure("Sign-in failed.") }
            try Cloud.save(token)
            signedIn = true
            phase = "Ready"
            launch()
            registerPhone()
            watch()
        } catch { phase = error.localizedDescription }
    }

    func signOut() async {
        guard !busy else { return }
        if let voipToken {
            do {
                _ = try await Cloud.request("/api/phone/voip",method:"DELETE",body:["token":voipToken])
            } catch { guidance = "Could not remove this phone. Check your connection and try again."; return }
        }
        events?.cancel(with:.normalClosure, reason:nil)
        events = nil
        try? Cloud.save(nil)
        nativeReady = false
        signedIn = false
        transcript = ""
        phase = "Sign in to CRUCI"
    }

    func registerPhone() {
        #if VOIP
        guard signedIn, let voipToken else { return }
        #if DEBUG
        let environment = "development"
        #else
        let environment = "production"
        #endif
        Task {
            do {
                _ = try await Cloud.request("/api/phone/voip", method:"POST",
                    body:["token":voipToken, "environment":environment,
                          "bundle_id":Bundle.main.bundleIdentifier ?? ""])
                nativeReady = true
                guidance = "Registered for iPhone calls"
            } catch {
                nativeReady = false
                guidance = "Foreground only · " + error.localizedDescription
            }
        }
        #endif
    }

    func pushRegistry(_ registry: PKPushRegistry, didUpdate credentials: PKPushCredentials,
                      for type: PKPushType) {
        guard type == .voIP else { return }
        voipToken = credentials.token.map { String(format:"%02x",$0) }.joined()
        registerPhone()
    }

    func pushRegistry(_ registry: PKPushRegistry, didInvalidatePushTokenFor type: PKPushType) {
        if let token = voipToken {
            Task { _ = try? await Cloud.request("/api/phone/voip", method:"DELETE", body:["token":token]) }
        }
        voipToken = nil
        nativeReady = false
        guidance = "Phone registration expired"
    }

    func pushRegistry(_ registry: PKPushRegistry, didReceiveIncomingPushWith payload: PKPushPayload,
                      for type: PKPushType, completion: @escaping () -> Void) {
        // CallKit must be notified during this delegate invocation, before network work.
        report(payload.dictionaryPayload["call_id"] as? String ?? "", completion:completion)
    }

    private func report(_ id:String, completion:@escaping () -> Void) {
        let uuid = UUID()
        let update = CXCallUpdate()
        update.localizedCallerName = "CRUCI"
        update.remoteHandle = handle
        update.supportsHolding = false
        update.supportsGrouping = false
        update.supportsUngrouping = false
        update.supportsDTMF = false
        let accepted = !busy && signedIn && id.range(of:"^[a-f0-9]{12}$",options:.regularExpression) != nil
        if accepted {
            current = uuid
            incomingID = id
            busy = true
            ringing = true
            phase = "Incoming call"
            transcript = ""
        }
        provider.reportNewIncomingCall(with:uuid, update:update) { [weak self] error in
            defer { completion() }
            guard let self else { return }
            if error != nil {
                if self.current == uuid { self.reset("Call unavailable") }
                return
            }
            guard accepted, self.current == uuid else {
                self.provider.reportCall(with:uuid, endedAt:Date(), reason:.failed)
                return
            }
            self.watch()
            if self.ringing { self.expire(uuid, seconds:55) }
            Task { @MainActor in
                let info = try? await Cloud.request("/api/phone/internet/" + id)
                if let info, self.current == uuid, self.ringing, info["status"] as? String != "ringing" {
                    self.endRemote(.remoteEnded,"Call ended")
                }
            }
        }
    }

    private func watch() {
        guard events == nil, signedIn, foreground || busy else { return }
        let ws = Cloud.socket("events")
        events = ws
        Task {
            do {
                while events === ws {
                    let message = try await ws.receive()
                    guard events === ws, case .string(let text) = message,
                          let obj = try JSONSerialization.jsonObject(with:Data(text.utf8)) as? [String:Any],
                          let id = obj["call_id"] as? String else { continue }
                    let kind = obj["type"] as? String
                    if kind == "incoming_call", foreground, !nativeReady, !busy {
                        report(id) {}
                    } else if kind == "call_status", id == incomingID, ringing {
                        endRemote(.remoteEnded,"Call answered elsewhere or declined")
                    }
                }
            } catch {
                guard events === ws else { return }
                events = nil
                try? await Task.sleep(nanoseconds:4_000_000_000)
                watch()
            }
        }
    }

    func dial() {
        guard !busy else { return }
        AVAudioSession.sharedInstance().requestRecordPermission { granted in
            Task { @MainActor in
                guard granted else { self.phase = "Allow microphone access in Settings"; return }
                guard !self.busy else { return }
                let uuid = UUID()
                self.current = uuid
                self.busy = true
                self.phase = "Calling CRUCI…"
                self.transcript = ""
                self.submit(CXStartCallAction(call:uuid, handle:self.handle))
            }
        }
    }

    func answer() { if let current { submit(CXAnswerCallAction(call:current)) } }
    func hangUp() { if let current { submit(CXEndCallAction(call:current)) } }
    func toggleMute() { if let current { submit(CXSetMutedCallAction(call:current,muted:!muted)) } }
    private func submit(_ action:CXCallAction) {
        control.request(CXTransaction(action:action)) { [weak self] error in
            guard let error else { return }
            Task { @MainActor in
                guard let self, self.current == action.callUUID else { return }
                if action is CXStartCallAction { self.reset(error.localizedDescription) }
                else { self.phase = error.localizedDescription }
            }
        }
    }

    func provider(_ provider:CXProvider, perform action:CXStartCallAction) {
        provider.reportOutgoingCall(with:action.callUUID,startedConnectingAt:Date())
        connect(action)
    }
    func provider(_ provider:CXProvider, perform action:CXAnswerCallAction) {
        guard AVAudioSession.sharedInstance().recordPermission == .granted else {
            action.fail()
            endRemote(.failed,"Open CRUCI and grant microphone access first")
            return
        }
        connect(action)
    }
    private func connect(_ action:CXCallAction) {
        guard current == action.callUUID else { action.fail(); return }
        ringing = false
        phase = "Connecting…"
        do { try Voice.configure() }
        catch { action.fail(); endRemote(.failed,error.localizedDescription); return }
        // Let CallKit activate audio. Hold playback until both audio and the server are ready.
        let ws = Cloud.socket("live",call:incomingID)
        live = ws
        action.fulfill()
        expire(action.callUUID,seconds:100)
        Task {
            do {
                while live === ws {
                    let msg = try await ws.receive()
                    guard live === ws else { return }
                    switch msg {
                    case .data(let bytes): voice.play(bytes)
                    case .string(let text):
                        let data = try JSONSerialization.jsonObject(with:Data(text.utf8)) as? [String:Any]
                        switch data?["type"] as? String {
                        case "ready":
                            ready = true
                            timeout?.cancel()
                            if incomingID == nil, let current {
                                provider.reportOutgoingCall(with:current,connectedAt:Date())
                            }
                            beginAudio()
                        case "interrupted": voice.interrupt()
                        case "transcript_model":
                            transcript = String((transcript + (data?["text"] as? String ?? "")).suffix(320))
                        case "turn_complete": transcript += "\n"
                        case "error": endRemote(.failed,"Voice session ended. Call again.")
                        default: break
                        }
                    @unknown default: break
                    }
                }
            } catch { if live === ws { endRemote(.failed,"Voice connection lost") } }
        }
    }

    private func expire(_ uuid:UUID, seconds:UInt64) {
        timeout?.cancel()
        timeout = Task {
            do { try await Task.sleep(nanoseconds:seconds * 1_000_000_000) } catch { return }
            if current == uuid { endRemote(.unanswered,"Call timed out") }
        }
    }
    func provider(_ provider:CXProvider, didActivate audioSession:AVAudioSession) {
        activated = true
        beginAudio()
    }
    func provider(_ provider:CXProvider, didDeactivate audioSession:AVAudioSession) {
        activated = false
        voice.stop()
    }
    private func beginAudio() {
        guard activated, ready, busy else { return }
        do { try voice.activate(); phase = "In conversation" }
        catch { endRemote(.failed,"Could not start microphone") }
    }
    private func send(_ data:Data) {
        guard ready, let ws = live, pending < 12 else { return }
        pending += 1
        ws.send(.data(data)) { [weak self] error in
            Task { @MainActor in
                guard let self, self.live === ws else { return }
                self.pending -= 1
                if error != nil { self.endRemote(.failed,"Audio connection lost") }
            }
        }
    }
    func provider(_ provider:CXProvider, perform action:CXSetMutedCallAction) {
        muted = action.isMuted
        voice.muted = muted
        if muted { live?.send(.string("{\"type\":\"audio_stream_end\"}")) { _ in } }
        action.fulfill()
    }
    func provider(_ provider:CXProvider, perform action:CXEndCallAction) {
        if let id = incomingID, ringing {
            Task { _ = try? await Cloud.request("/api/phone/internet/\(id)/decline",method:"POST") }
        }
        reset("Call ended")
        action.fulfill()
    }
    func providerDidReset(_ provider:CXProvider) { reset("Ready") }
    private func endRemote(_ reason:CXCallEndedReason,_ message:String) {
        if let current { provider.reportCall(with:current,endedAt:Date(),reason:reason) }
        reset(message)
    }
    private func reset(_ message:String) {
        timeout?.cancel()
        voice.stop()
        live?.cancel(with:.normalClosure, reason:nil)
        live = nil
        ready = false
        activated = false
        busy = false
        ringing = false
        muted = false
        voice.muted = false
        pending = 0
        current = nil
        incomingID = nil
        phase = message
        if !foreground { setForeground(false) }
    }
}
