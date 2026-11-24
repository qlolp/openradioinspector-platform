# OpenRadioInspector Field for iPhone 0.1.0

Open a closed Android Field session from Files, or follow an existing session on a paired Mac or Raspberry Pi. The SwiftUI app targets iPhone on iOS 17 and later. It uses the shared Swift SDK and the version 1 field archive reader. Each selected source retains its integer frequencies, recorded levels, original units, acquisition interval and opaque identifier. Notes and GPS fixes open through the links recorded in the file.

## Offline review

Choose **Архив → Открыть из Файлов**, or tap an `.orifield` document in Files and choose ORI Field. The app keeps the Files read lease while the document is open. Closing it or selecting another file cancels the provider request and the current verification, then releases the previous lease. It verifies record counts, hashes, CRCs and cross-references before showing the session. Tap a row for its original record. From a spectrum use **Исходные значения** for the individual frequency and level pairs.

App Review can use **Архив → Открыть учебный выезд** immediately after launch, including in airplane mode. Tap **Заметка**, follow **Исходный свип**, then **Исходные значения**. Return to the spectrum and follow **GPS**. This exercise uses the repository's synthetic archive, requires no account, location permission, radio equipment or server, and includes a receiver observation in its reported S-meter units. [Field archive specification](../../docs/field-archive.md)

## Paired local reader

1. Use a Rust core on the same Wi-Fi network with LAN TLS enabled and a certificate for its actual DNS name or IP address. Follow the node installation instructions. The HTTPS origin includes the node's configured port. [Node TLS setup](../../docs/rust-core.md)
2. Transfer the public `.ori-runtime/security/public-ca.pem` to Files. On the node, display its SHA-256 fingerprint with `openssl x509 -in PATH/TO/public-ca.pem -noout -fingerprint -sha256`. Keep the CA private key on the node.
3. Issue `ori-core pair --data-dir NODE_DATA_DIR --scope reader` on the node. In **Узел**, enter the HTTPS origin, choose the public CA certificate, compare the fingerprint with the node, confirm it and enter the one-time code. Allow Local Network when iOS prompts. The reader checks the server's hostname, certificate chain, current validity and reader scope. Trust is local to this pairing.
4. Choose a session and an analyzer to see its most recent saved sweep. **История спектра** pages archived sweeps and opens each original. Choose a receiver to see its recent observations, reported frequency, mode and original S-meter unit. The event list shows the latest 64 committed entries after catching up from its cursor. An event carrying a measurement reference opens the exact **Исходный свип** or **Исходное наблюдение** for its session and stream. An interrupted foreground connection resumes from the last validated page. Reopening the app starts from the 32 most recent node events. History remains pageable on the node.
5. **Отключиться** stops the foreground connection. **Удалить сопряжение** can revoke the current credential on the node or forget the local copy when offline. The credential, origin and CA are held together in the device-only Keychain. After a CA rotation, pair again with the replacement certificate.

When an event’s original has moved out of the working database, a capable node
returns the exact original from a verified, registered restore. If the node
only has the catalog entry, the phone displays the volume to connect, the UTC
day and the segment SHA-256 so the node operator can restore and register it.
Reopen the same event after registration. Ambiguous matches list their nodes
and volumes so the operator can check the event’s origin. [Archive recovery on the node](../../docs/archive-history.md)

## Build and distribution

Open `clients/ios/Field.xcodeproj` and choose scheme **Field**. CI uses Xcode 27.2 / Swift 6.4.2, an iOS simulator runtime and the repository's local Swift packages. From the repository root run the following in a fresh output directory.

```sh
xcrun swift test --package-path macos/SpektrKomandy
bash clients/ios/ci/simulator.sh "$(mktemp -d)"
```

For the TLS integration test, first build `cargo build --locked -p ori-core` and set `ORI_FIELD_CORE="$PWD/target/debug/ori-core"` for the script. CI supplies this binary and starts a disposable loopback replay core containing the checked-in synthetic measurement fixture. The iOS test rejects a different CA and hostname, pairs with a scoped code, inspects spectrum and receiver observations, resumes the committed event ledger and revokes the reader.

The script creates its own iPhone simulator, runs app and UI tests, and compiles the Release configuration for a generic iOS device. The simulator tests use synthetic fixtures. The test bundle also opens the recorded Android-emulator export. CI does not upload to Apple or require a distribution certificate.

The Xcode resource phase copies the repository's MIT copyright and license into `Field.app/LICENSE`. The application links three local packages from this repository. CommonCrypto, Security, CryptoKit, Foundation, SwiftUI and zlib come from the Apple platform SDK. The device build checks the bundled license against the repository bytes.

The bundle identifier is `org.openradioinspector.field`, version `0.1.0`, initial build `1`. TestFlight and App Store distribution follow Android hardware acceptance of the field format. For that second wave, register the bundle ID in the operator's Apple Developer team, set the team in Xcode, and archive the **Release** scheme for iOS with a new build number for each upload. Validate the signed archive in Organizer. Record the TestFlight build, iPhone model and OS, offline Files handoff, source/notes/GPS parity, Local Network denial and re-enable, trustworthy certificate rejection, credential revocation and history catch-up on a paired real node before requesting review. Direct USB-C instrument support is outside this version's feature set.

In App Review notes, direct the reviewer to the offline synthetic exercise above. **Архив → О приложении** opens the bundled privacy and support documents, including in airplane mode. **Открыть в браузере** opens the corresponding public address in the browser when the reader requests it. The publisher's support and privacy contact is 9218907903@mail.ru.

For App Store Connect, enter the two addresses after Pages is deployed and both return readable HTML anonymously from the intended territories. Record the owner’s distribution rights for the signed build, storefronts and listing images. Verify the store privacy answers against its privacy manifest and observed behavior. The app reads location records already present in user-selected archives, requests Local Network access to read from the chosen paired node over HTTPS, and keeps the pairing credential in device-only Keychain. It has no Core Location permission, analytics or tracking SDK. The signed archive, TestFlight installation and real-node read remain acceptance steps for the iPhone wave. Run `python -m tools.field.build_pages --print-urls` at the project root for the privacy and support URLs. [Configured site](../../docs/field/public-site.txt)
