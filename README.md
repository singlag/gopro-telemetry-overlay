# GoPro Telemetry Overlay Subtitle Generator

A zero-dependency Python tool that parses the GPMF telemetry track (gpmd) directly from GoPro MP4 files and generates styled .ass subtitles. It renders a clean telemetry HUD overlay in your media player showing shutter speed, shutter angle, ISO, white balance, and optional GPS speed/altitude, gyro, acceleration, and temperature data.
Built purely with the Python standard library—no pip packages or ffmpeg required (unless using --burn to hardcode subtitles into the video).

## Quick Start (Windows)

Simply drag and drop your MP4 file(s) onto overlay.bat. It will generate a matching .ass file in the same directory (e.g., GX010440.MP4 → GX010440.ass).
Open the video in mpv, VLC, PotPlayer, or MPC-HC, and the telemetry overlay will load automatically (mpv is recommended for the smoothest high-framerate .ass rendering).
Alternatively, run via command line:
bash
```
py gopro_telemetry_overlay.py GX010440.MP4
py gopro_telemetry_overlay.py GX010440.MP4 GX010441.MP4
```

## Telemetry Display & Fields

By default, --fields shutter,iso,wb,gyroaxes,accelaxes,temp is used, rendering as:
```
1/120s 180°  ISO 2665  WB 5500K
```

• 180° Shutter Rule Alert: Shutter angle is automatically calculated based on the video's frame rate (e.g., 1/120s at 60fps = 180°). Whenever the shutter angle drops slower than 200°, the shutter readout turns orange so you can spot broken 180° shutter caps at a glance (disable with --slow-angle 0).
• Auto-Skip Missing Streams: If a requested stream doesn't exist in the file (e.g., GPS was turned off), it is automatically skipped without errors.

Available Fields (--fields)


Field	Description	Example Output
shutter	Shutter speed & shutter angle	1/120s 180°
iso	Sensor ISO	ISO 2665
wb	Color temperature (White Balance)	WB 5500K
gps	Speed (km/h) & altitude	45.2 km/h 120m
gpspos	GPS latitude & longitude	22.369, 114.128
gyro	Gyroscope angular velocity (°/s)	12.5 °/s
accel	Accelerometer force (g)	1.02 g
temp	Camera/sensor temperature	38°C

Available Fields (--fields)
Example: --fields shutter,iso,wb,gps,gyro

CLI Options

text
--list              List all available GPMF streams and sample rates in the file
--format srt|both   Export standard .srt (styling/position controlled by player, no HUD box)
--csv               Also export merged telemetry data to a .csv file
--burn              Hardcode the overlay into <filename>_overlay.mp4 using ffmpeg
--position tl|tr|bl|br  Overlay corner position (default: bottom-left 'bl')
--font-size N       Custom font size (default: auto-scaled to video height)
--rate HZ           Maximum overlay refresh rate per second (default: 30)
--offset SEC        Time shift in seconds (use negative values if trimmed in Gyroflow)
--out DIR           Custom output directory


## Limitations

• Original Files Only: Requires original GoPro .MP4 (or .LRV) files. Videos exported from NLEs, Gyroflow, or re-encoded via other tools typically strip the gpmd metadata track (the script will notify you if the track is missing).
• Text HUD Only: Because this relies on subtitle formats, it cannot render graphical gauges, speedometers, charts, or GPS maps. If you need graphical visualizations, use --csv to export the raw data for external plotting tools.
• Time Synchronization: Start times for each GPMF payload are extracted directly from the MP4 stts box, with sub-samples evenly distributed across the payload duration. Tested against goprotelemetryextractor CSV timestamps with under 1 frame of variance—more than accurate enough for real-time overlay playback.

## Verification

• Synthetic MP4 Test Suite (test_synthetic.py): Passed parsing for SHUT, ISOE, WBAL, GPS5, GYRO, and ACCL, SCAL scaling factors, slow-shutter orange highlighting, and .ass / .srt / .csv exports.
Would you like me to:
Combine the Chinese and English versions into a single bilingual README.mdAdd prerequisites/installation steps (e.g., Python version requirements)Review or refine the overlay.bat script for drag-and-drop error handling



# GoPro Telemetry Overlay 字幕產生器

用 Python 直接讀 GoPro MP4 入面嘅 GPMF telemetry track（`gpmd`），
生成 `.ass` 字幕檔，喺播放器入面以 telemetry 面板形式顯示：
快門速度、快門角度、ISO、白平衡，仲可以加 GPS 速度／高度、
gyro、加速度等。純 Python stdlib，唔使 pip 裝任何嘢，唔使 ffmpeg
（除非要用 `--burn` 燒入影片）。

## 最簡單用法（Windows）

將 MP4 拖去 `overlay.bat` 上面放手，就會喺 MP4 同一個資料夾
生成同名 `.ass`（例如 `GX010440.MP4` → `GX010440.ass`）。
用 mpv / VLC / PotPlayer / MPC-HC 開條片，字幕會自動載入。

或者用 command line：

```
py gopro_telemetry_overlay.py GX010440.MP4
py gopro_telemetry_overlay.py GX010440.MP4 GX010441.MP4
```

## 顯示內容

預設 `--fields shutter,iso,wb,gyroaxes,accelaxes,temp`，例如：

```
1/120s 180°   ISO 2665
WB 5500K
```

- 快門角度由影片 fps 自動計（60fps 時 1/120s = 180°）。
  角度慢過 200° 嗰陣快門嗰截會變橙色，方便一眼睇到
  180° cap 有冇守住（`--slow-angle 0` 可以熄）。
- 可選欄位：`shutter, iso, wb, gps`（速度 km/h + 高度）、
  `gpspos`（經緯度）、`gyro`（°/s）、`accel`（g）、`temp`。
  例：`--fields shutter,iso,wb,gps,gyro`
- 檔案入面冇嘅 stream 會自動跳過（例如你 GPS off 就冇 gps）。

## 其他選項

```
--list                 列出檔案入面所有 GPMF stream 同取樣率
--format srt|both      出 .srt（位置/樣式由播放器決定，冇面板效果）
--csv                  同時輸出合併 telemetry CSV
--burn                 用 ffmpeg 將 overlay 燒入 <名>_overlay.mp4
--position tl|tr|bl|br 面板位置（預設左下 bl）
--font-size N          字體大小（預設跟影片高度自動）
--rate HZ              每秒最多更新次數（預設 30）
--offset 秒            時間平移（Gyroflow trim 咗片頭就用負數）
--out 資料夾           輸出位置
```

## 限制

- 要用原裝 MP4（或者 .LRV）。剪輯軟件 export、Gyroflow export、
  重新壓縮過嘅片通常已經冇咗 telemetry track，程式會報錯話你知。
- 呢個係字幕面板，唔係 Telemetry Overlay 嗰種圖表／儀表／地圖
  gauge；字幕格式做唔到嗰啲。如果之後想要圖表式，可以用
  `--csv` 出數據再畫，或者用 ffmpeg 畫圖燒入去。
- 時間同步：用 MP4 嘅 stts 表攞每個 GPMF payload 嘅開始時間，
  payload 入面嘅取樣點平均分佈，同 goprotelemetryextractor
  嘅 CSV 時間戳對照過，誤差喺一格畫面之內，睇 overlay 綽綽有餘。

## 驗證狀態

- 合成 MP4 測試（`test_synthetic.py`）：SHUT/ISOE/WBAL/GPS5/
  GYRO/ACCL 解析、SCAL 縮放、慢快門 highlight、.ass/.srt/CSV
  輸出全部通過。
