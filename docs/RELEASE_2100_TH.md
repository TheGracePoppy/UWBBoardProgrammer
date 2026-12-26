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
$env:UBP_LOCAL_SDK_WORKSPACE = 'C:/UWB/SDK'
& $py tools/build_firmware_auto_survey_v2.py --roles master slave2 slave3 slave4
& $py tools/build_firmware_battery_recovery_v1.py --roles tag_ble_calibration
```
The first command targets MA1, SA1, SA2 and SA3. The second targets T1. For MA2 use build('master', master_slot=5), SA4 use build('slave6') and T2 use build('tag_ble_calibration',tag_slot=2) with the respective modules, each in its own Python process. Verify each new image and its provisioned address on the bench before use. Output goes to firmware/releases/_experimental. See firmware/source/v22-auto-survey-mac and v25-battery-radio-recovery. Use the shipped binaries for preassigned identities when vendor SDK inputs are unavailable. Do not overwrite old images.
