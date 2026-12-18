import SwiftUI
import UIKit
import AVFoundation

@MainActor
final class AppDelegate: NSObject, UIApplicationDelegate {
    func application(_ application: UIApplication, didFinishLaunchingWithOptions options: [UIApplication.LaunchOptionsKey:Any]? = nil) -> Bool {
        Calls.shared.launch()
        return true
    }
}

@main
struct CRUCIApp: App {
    @UIApplicationDelegateAdaptor(AppDelegate.self) var delegate
    var body: some Scene {
        WindowGroup { Home().preferredColorScheme(.dark) }
    }
}

struct Home: View {
    @ObservedObject private var calls = Calls.shared
    @Environment(\.scenePhase) private var scene
    @State private var pin = ""
    @State private var micOK = AVAudioSession.sharedInstance().recordPermission == .granted
    private let mint = Color(red:0.34, green:0.96, blue:0.81)
    var body: some View {
        ZStack {
            LinearGradient(colors:[Color(red:0.04,green:0.10,blue:0.19),Color(red:0.025,green:0.03,blue:0.08)],startPoint:.top,endPoint:.bottom).ignoresSafeArea()
            ScrollView {
                VStack(spacing:24) {
                    HStack {
                        Text("CRUCI").font(.headline).tracking(4)
                        Spacer()
                        if calls.signedIn && !calls.busy {
                            Button("Sign out") { Task { await calls.signOut() } }.foregroundStyle(.secondary)
                        }
                    }
                    .padding(.top,14)
                    ZStack {
                        Circle().fill(mint.opacity(0.055)).frame(width:188,height:188)
                        Circle().stroke(mint.opacity(calls.busy ? 0.8 : 0.25)).frame(width:160,height:160)
                        Image("Logo").resizable().scaledToFit().frame(width:124,height:124).clipShape(Circle())
                    }.accessibilityHidden(true).padding(.top,16)
                    VStack(spacing:9) {
                        Text(calls.signedIn ? "CRUCI" : "Welcome").font(.system(size:38,weight:.semibold,design:.rounded))
                        Text(calls.phase).foregroundStyle(mint).multilineTextAlignment(.center)
                    }
                    if !calls.signedIn {
                        SecureField("CRUCI access PIN",text:$pin)
                            .keyboardType(.numberPad).textContentType(.password)
                            .padding().background(.white.opacity(0.08),in:RoundedRectangle(cornerRadius:16))
                        Button(calls.signingIn ? "Connecting…" : "Unlock CRUCI") {
                            let secret = pin
                            pin = ""
                            Task { await calls.signIn(secret) }
                        }.buttonStyle(Pill(fill:mint)).disabled(pin.isEmpty || calls.signingIn)
                    } else if calls.busy {
                        Text(calls.transcript.isEmpty ? "தமிழ்  ·  English" : calls.transcript)
                            .lineLimit(6).multilineTextAlignment(.center).foregroundStyle(.secondary)
                        HStack {
                            if calls.ringing {
                                Button("Answer") { calls.answer() }.buttonStyle(Pill(fill:mint))
                            } else {
                                Button(calls.muted ? "Unmute" : "Mute") { calls.toggleMute() }
                                    .buttonStyle(Pill(fill:.white))
                            }
                            Button(calls.ringing ? "Decline" : "End call") { calls.hangUp() }
                                .buttonStyle(Pill(fill:Color(red:1,green:0.42,blue:0.47)))
                        }
                    } else {
                        Text("தமிழ்  ·  English").foregroundStyle(.secondary)
                        if !micOK {
                            Button("Enable microphone") {
                                let audio = AVAudioSession.sharedInstance()
                                if audio.recordPermission == .denied {
                                    UIApplication.shared.open(URL(string:UIApplication.openSettingsURLString)!)
                                } else {
                                    audio.requestRecordPermission { allowed in
                                        DispatchQueue.main.async { micOK = allowed }
                                    }
                                }
                            }.buttonStyle(Pill(fill:mint))
                        } else {
                            Button { calls.dial() } label: { Label("Call CRUCI",systemImage:"phone.fill") }
                                .buttonStyle(Pill(fill:mint))
                        }
                        VStack(alignment:.leading,spacing:10) {
                            Label("Incoming calls",systemImage:"phone.arrow.down.left").font(.headline)
                            Text(calls.guidance.isEmpty ? "Waiting for phone registration…" : calls.guidance)
                                .font(.subheadline).foregroundStyle(.secondary)
                            #if VOIP
                            if !calls.nativeReady {
                                Button("Retry registration") { calls.registerPhone() }.tint(mint)
                            }
                            #endif
                        }.frame(maxWidth:.infinity,alignment:.leading).padding(18)
                            .background(.white.opacity(0.055),in:RoundedRectangle(cornerRadius:20))
                        Link("Open CRUCI dashboard",destination:URL(string:"https://cruci.example.invalid")!).tint(mint)
                    }
                }.padding(.horizontal,24).padding(.bottom,28).frame(maxWidth:520)
            }
        }
        .onAppear { calls.setForeground(scene == .active) }
        .onChange(of:scene) { phase in
            if phase == .active { micOK = AVAudioSession.sharedInstance().recordPermission == .granted }
            if phase != .inactive { calls.setForeground(phase == .active) }
        }
    }
}

struct Pill: ButtonStyle {
    var fill: Color
    func makeBody(configuration:Configuration) -> some View {
        configuration.label.font(.headline).foregroundStyle(.black).frame(maxWidth:.infinity)
            .padding(.vertical,17).background(fill,in:Capsule()).opacity(configuration.isPressed ? 0.65 : 1)
    }
}
