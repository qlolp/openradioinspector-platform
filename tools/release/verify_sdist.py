#!/usr/bin/env python3
"""Check actual source archives contain native build inputs and empty packages."""
import sys
import tarfile

required = {
    'LICENSE',
    'NOTICE',
    'crates/ori-archive/src/schema_v6.sql',
    'crates/ori-archive/src/receiver_panorama/schema.sql',
    'radioinspector/sweep_summary_index.sql',
    'research/LICENSE',
    'third_party/webui-notices.json',
    'third_party/cargo-notices.json',
    'clients/android/notices/README.md',
    'radioinspector/tinysa/menu.json',
    'radioinspector/web/static/instrument.html',
    'radioinspector/web/static/instrument.js',
    'radioinspector/web/static/instrument.css',
    'radioinspector/windows/tinysa.py',
    'macos/DvoynoyObzor/TinySAControlPane.swift',
    'macos/SpektrKomandy/Sources/SpektrKomandy/PlatformTinySAControl.swift',
    'tests/fixtures/spectrum-presentation-v1.json',
    'clients/web/e2e/graphics-fixture.mjs',
    'tests/test_windows_spectrum_view.py',
    'tests/test_webui_spectrum_view.py',
    'tests/webui_spectrum_view.cjs',
    'radioinspector/windows/spectrum_view.py',
    'radioinspector/web/static/spectrum-view.js',
    'macos/SpektrKomandy/Sources/SpektrKomandy/PlatformSpectrumPresentation.swift',

    'macos/DvoynoyObzor.xcodeproj/project.pbxproj',
    'macos/DvoynoyObzor/ContentView.swift',
    'macos/SpektrKomandy/Package.swift',
    'macos/Package.swift',
    'packaging/macos/build.sh',
    'radioinspector/web/static/platform.js',
    'radioinspector/windows/__init__.py',
}
with tarfile.open(sys.argv[1]) as archive:
    names = {m.name.split('/',1)[1] for m in archive if '/' in m.name}
missing = required-names
if missing:
    raise SystemExit('Missing source build inputs: '+', '.join(sorted(missing)))
print('Source build inputs present')
