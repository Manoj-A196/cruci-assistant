# CRUCI for Mac

CRUCI runs a local web dashboard while your Mac is awake and the launcher is open. Internet access is required for installation and AI requests. Provider quotas and charges may apply.

## First launch

1. Extract CRUCI-Mac.zip. Keep the CRUCI folder together. Install [Python 3.12 for macOS](https://www.python.org/downloads/macos/) if needed. Python 3.11 also works.
2. For the supplied credentials, place CRUCI.keys next to Start CRUCI.command in the extracted folder. Keep the unlock password separate. You can also skip the file and enter your own keys.
3. Double-click Start CRUCI.command. This is an unsigned source distribution. Review the files before running. If executable permissions are missing, open Terminal in the extracted folder and run `/bin/bash "Start CRUCI.command"`. Initial dependency installation can take several minutes. Chromium is optional for browser tasks.
4. Enter the unlock password when prompted and create a private 6–12 digit PIN. Hidden entries show no characters. The login Keychain stores the imported keys, PIN and session secret under CRUCI. Remove the transfer files after setup. To change keys, run `/bin/bash "Start CRUCI.command" --keys`. Press Return at the unlock prompt for manual entry.
5. Press Return for chat and voice, or enter y to allow desktop actions for this session. Sign in at [CRUCI](http://localhost:8765) with your new PIN. Keep Terminal open. Press Control-C to stop the server.

## Try it

Ask for a short reply in English or Tamil. Start Live and allow the browser to use your microphone. The FRIDAY preset uses Gemini Sulafat with Irish English delivery instructions. Gemini supplies live audio. NVIDIA backs up text chat.

With desktop mode enabled, try “Open TextEdit” and “Show system health.” For typing and clicking, grant Accessibility to the launching app identified by macOS in System Settings → Privacy & Security. For [screen capture](https://support.apple.com/en-euro/guide/mac-help/mchld6aa7d23/27/mac/27), grant Screen Recording access when prompted and restart. OCR uses [Apple Vision](https://developer.apple.com/documentation/Vision/VNImageRequestHandler) on the primary display. Focus the intended app first. Pasting replaces clipboard contents. Move the pointer to a screen corner to trigger the automation fail-safe.

Preview starts paused. Desktop mode grants broad control of the signed-in session. Supervise it. Screen content, prompts and selected documents can go to configured AI providers.

In Finder, use Go → Go to Folder to open `~/Library/Application Support/CRUCI`. The data folder stores settings and local history. Documents go in Workspace. Assistant file actions and health checks require desktop mode.

## Connect your Google account

Enable Gmail and Google Calendar APIs in your own Google Cloud project. Configure OAuth consent and add your email as a test user if needed. Create a Web application OAuth client with the exact redirect URI below.

`http://localhost:8765/api/google/callback`

Open the dashboard at localhost, then Assistant → Google. Select the downloaded client JSON, enter the PIN and authorize your account. The app requests Gmail read and compose access plus Calendar events and availability. Review proposed sends and changes before approving with your PIN. Keep the client file private.

## Optional developer sources

Dockerfile, render.yaml and Firestore rules are templates for a separate deployment. Configure your own HTTPS PUBLIC_BASE_URL without a trailing slash, matching Google redirect, private environment values and Firestore project. Localhost cannot ring a remote iPhone. This launcher does not install a remote agent or start at login.

The ios folder contains an Xcode project. Replace cruci.example.invalid in Swift with your own HTTPS backend host. Configure bundle identifiers and signing. Run ios/check-build.sh with Xcode for simulator builds. VoIP requires Apple entitlements and push credentials. No phone or carrier account is connected.

Run the automated suite with python -m pytest -q in the installed environment. Mac input and Keychain tests use mocks. Live hardware, account consent and calls need separate checks.
