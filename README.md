# UWB Board Programmer

Current release: **2.10.0**. [Windows x64 portable ZIP](deployment/windows-x64/2.10.0/UWB_Board_Programmer_2_10_0_Windows_x64.zip) with eight board identities and an offline example in `examples/6A2T.json`. Extract the entire folder, then open the EXE. [Build and field guide](docs/RELEASE_2100_TH.md).

<img src="resources/branding/logo-v1.png" width="104" alt="UWB Board Programmer logo">

A Windows desktop workspace for preparing Murata Type2BP / Type2DK EVKs, acquiring real UWB RF timestamps, computing 3D positions on the PC and forwarding accepted live positions to the RTLS Platform.

| Positioning mode | Hardware | Measurements |
| --- | --- | --- |
| TDoA + AoA, 3D | 3 Type2BP anchors + 1 Type2DK tag | Two RF time differences and verified azimuth/elevation |
| TDoA, 3D | 4 Type2BP anchors + 1 Type2DK tag | Three RF time differences; no AoA used |

Four-anchor 3D TDoA requires non-coplanar surveyed anchor positions. Four receivers are a minimum configuration: ambiguous roots, poor geometry, stale clocks and excessive uncertainty are rejected. The USB arrival time is never used as the RF arrival timestamp.

The interface switches between **English and ไทย**. Device assignments, geometry, RF clocks, local recording, offline replay and RTLS publishing adapt to the selected mode. The default interface language is English; subsequent choices are saved in new local settings files.

## Open on the prepared PC

Double-click **UWB Board Programmer** on the desktop, or `Start_UWB_Board_Programmer.cmd` in this folder. Keep the release inside this workspace so it can find firmware bundles, assets and local tools.

## Guides

- [ชุดส่งมอบ 2.10.0](deployment/windows-x64/2.10.0) ประกอบด้วยโปรแกรม Windows, ZIP ซอร์สโค้ด, คู่มือ Word และ PDF พร้อม [SHA-256 ของทุกไฟล์](deployment/windows-x64/2.10.0/SHA256SUMS.txt)
- [คู่มือ Word ฉบับส่งมอบ](deployment/windows-x64/2.10.0/User_Guide_UWB_2.10.0_Rev2.docx) และ [คู่มือ PDF ฉบับส่งมอบ](deployment/windows-x64/2.10.0/User_Guide_UWB_2.10.0_Rev2.pdf)
- [English user guide](docs/USER_GUIDE_EN.v1.md)
- [คู่มือภาษาไทย](docs/USER_GUIDE_TH.v1.md)
- [Build and local vendor inputs](docs/BUILD_EN.v1.md)
- [Architecture and measurement assumptions](docs/ARCHITECTURE_EN.v1.md)

## Source and local data

The active source is `app/revisions/v20`. Earlier revisions remain available for review. The original project folder and RTLSSimulator are preserved. Profiles, language choices, recordings, flash logs and credentials are stored locally in new files. Gateway tokens use Windows DPAPI. The 2.9 launcher uses a separate data workspace by default so new window profile fields do not affect 2.8.3.

This repository contains application source, custom host firmware source, tests, documentation and the original editable vector logo. The verified Windows payload is under `deployment/windows-x64`. Raw vendor SDKs, compilers, build environments and user data are excluded from Git. Supply the locally licensed vendor inputs described in the build guide to rebuild firmware.

**Validation:** software tests and compilation are separate from hardware validation. Flashing the EVKs, RF timing/AoA axes, battery operation and live positioning on RTLS still require tests with real boards. No synthetic or replay positions are published by the normal application.
