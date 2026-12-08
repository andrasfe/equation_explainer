# Blackboard for iPhone

The phone side of the phone link. It shows the board that is open in the Equation Explainer app on your Mac,
one pane at a time, and everything you do on it happens on the Mac:

- **Swipe** left and right between panes, and the Mac moves to the same pane.
- **Type** and the Mac's composer shows it as you type. **write ↵** puts it on the board.
- **Highlight** text or part of a paper, then tap **ask ↳** to ask a side question about it.
- Tap a side question's chip to open it. **✕** closes it, and **‹ ›** step through a paper passage by passage.
- **☰** lists the Mac's boards and switches the Mac to one.

The app is a native shell (`BoardRemote/`) around the same web page as the Mac (`shared/web/mobile.html`, copied
into the app when it is built). It holds no boards itself.

## Install it on your phone (no App Store)

You need Xcode on the Mac and an Apple ID.

1. `make ios-open` (or open `ios/BoardRemote.xcodeproj`).
2. Select the **BoardRemote** target ▸ **Signing & Capabilities** ▸ **Team**: pick your Apple ID (Xcode ▸
   Settings ▸ Accounts adds one). If Xcode says the bundle identifier is taken, change
   `dev.equationexplainer.remote` to something of your own, such as `com.yourname.blackboard`.
3. Plug in the iPhone and turn on **Developer Mode** (Settings ▸ Privacy & Security, the phone restarts). Pick the
   phone as the run destination and press **Run**.
4. The first time, iOS asks you to trust the developer: Settings ▸ General ▸ VPN & Device Management ▸ your
   Apple ID ▸ Trust.

With a free Apple ID the app runs for 7 days, then needs another **Run** from Xcode. Your pairing is kept. A paid
developer account makes that a year.

## Pair it with the Mac

1. On the Mac: **Board ▸ Phone Link…** (`⌥⌘I`), then turn on **Let my phone use this board**.
2. Point the iPhone's **Camera** at the QR code and tap the link. The app opens and pairs. Allow **Local Network**
   access when iOS asks.

Or, in the app, pick the Mac from the list and type the 6-digit code from the same window.

The Linux app pairs the same way: **Board ▸ Phone Link…** (`Ctrl+Alt+I`). The app calls it a Mac, but it is the
computer you picked. The QR code there needs `python3-qrcode`; without it, type the code.

The phone stays paired across restarts of either side. To unpair, use **Forget** in the Mac's window or **⋯ ▸
Forget** in the app.

## How it is kept private

- **Same local network only.** The Mac answers only devices on the same Wi-Fi or local network as its own
  Wi-Fi/Ethernet, and itself. Connections from the internet, VPN or tunnel interfaces are closed before any data is
  exchanged.
- **Encrypted.** Everything goes over TLS with a certificate the Mac makes for itself. The QR code carries its
  fingerprint, and the app trusts that certificate and nothing else. Pairing by typed code trusts the Mac you
  picked from the list on first contact.
- **Paired only.** The code works once, lasts 10 minutes, and is burnt after 5 wrong tries. Pairing gives the phone
  a random token, kept in its Keychain (this device only). The Mac keeps only the token's hash.
- **Off by default.** Nothing listens until you turn the link on, and turning it off closes every connection.
- **The Mac does the work.** Model calls are made on the Mac with its `.env`, so a confidential board still only
  goes to LM Studio. The phone never sees API keys, and only a flag stands in for the model's scratch work.

## Development

- `make ios-sim` builds the app and runs it in the iOS Simulator.
- In Debug builds, `xcrun simctl launch booted dev.equationexplainer.remote -EEPairURL 'eeboard://pair?…'` pairs
  without a camera.
- `-EEPhoneCheck 1` runs a round trip through the link (the board list, a swipe the Mac follows, a draft it shows,
  a paper's pages) and writes the result to the app's `Documents/phone-check.json`.
- `EE_REMOTE=1` on the Mac app turns the link on for that run only, without remembering it, and prints the pairing
  code to stderr.
- The phone page can be tried in a desktop browser at `https://<mac>:51791/m`.
