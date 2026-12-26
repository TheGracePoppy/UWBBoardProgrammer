# UWB Board Programmer 2.10.0 สำหรับ Windows x64

แตก ZIP ทั้งโฟลเดอร์ก่อนเปิด EXE ตรวจ SHA-256 เทียบกับ SHA256SUMS.txt ก่อนใช้งาน เปิดผัง examples/6A2T.json เพื่อดูตัวอย่างในเครื่อง ใช้ผังจริงที่ตรงกับ Site และ Floor เมื่อต้องการส่ง Cloud เลือกหน้า 03 แล้วข้ามการสอบเทียบมุมเพื่อใช้ TDoA ได้เมื่อยืนยันพิกัดแล้ว ส่วนการสอบเทียบมุมยังเปิดใช้ได้เมื่อต้องการ ดูแผนที่เต็มพื้นที่หน้า 04 โปรแกรมไม่เชื่อม BLE หรือ Cloud เมื่อเปิดเอง

## Source build
Use a Windows x64 checkout. Keep the proprietary SDK inputs on your own workstation. The portable EXE includes firmware for the bench and the DK6 utility. No SDK is needed for normal flashing. Extract the release under deployment/windows-x64/2.10.0 before using the commands below.
```powershell
py -3.13 -m venv runtime/build2100
$py = 'runtime/build2100/Scripts/python.exe'
& $py -m pip install -r deployment/requirements-2.9.0.lock.txt
& $py -m pytest -c pytest.windowed-tdoa.v1.ini tests/windowed_tdoa_v1
& $py app/revisions/v20/launch.py --cluster-preview
& $py tools/package_desktop_v20_release.py --preview --build-root runtime/rebuild-2100 --fleet-root "deployment/windows-x64/2.10.0/UWB Board Programmer 2.10.0"
```
Use a fresh output for each build. For building the firmware from source, use the SDK inputs in docs/BUILD_EN.v2.md and the roles below from the repository root. Do not edit the originals. Provide both SDKs, vendor patches and the ARM compiler before running the builders.
```powershell
& $py tools/build_board_2100.py MA1 --sdk-workspace C:/UWB/SDK
& $py tools/build_board_2100.py T2 --sdk-workspace C:/UWB/SDK
```
Select one board per run: MA1, SA1, SA2, SA3, MA2, SA4, T1, T2. Check the provisioned MAC and sha256 in the new bundle manifest under firmware/releases/_experimental before a bench test. Firmware builds do not open serial ports. The script needs the vendor SDK, patches, and GCC, which must be obtained separately. For desktop packaging extract the verified 2.9.0 archive inputs described in deployment/windows-x64/distribution.v17.json and put the three additional fleet files with manifest in firmware/releases/_fleet under the --fleet-root supplied above. Build a fresh copy each time.
