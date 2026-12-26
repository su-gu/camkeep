# CamKeep

View, move and record one Wi-Fi camera on your own computer. It is a single Python script that serves a page in your web browser at `http://127.0.0.1:8765`.

This project is not affiliated with, or endorsed by, CP Plus.

## Features

- Live video in the browser.
- Pan and tilt through Onvif, with on-screen buttons or the arrow keys (shown only if the camera reports that it supports movement).
- Continuous recording in MP4 clips of about 10 minutes. The video is copied without re-encoding; audio, if present, is converted to AAC.
- Playback of recordings in the browser.
- Automatic reconnect when the video stops arriving.
- Deletes its oldest clips when a size limit is reached or the disk is nearly full.
- Keeps the computer from going to sleep when idle (on macOS while the program is running, on Windows while recording).

## Status

- Recording is confirmed with a CP Plus CP-E45Q on macOS.
- Live video and pan/tilt have been tested only against a simulated camera so far.
- Windows is untested.

## Requirements

- Python 3.9 or newer.
- ffmpeg: either `ffmpeg` on your PATH, or the `imageio-ffmpeg` Python package.
- A camera with Onvif and/or RTSP, on the same network as the computer.

## Setup

Download `camera_recorder.py` (or clone this repository) and open a terminal in the folder that contains it.

### macOS

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install imageio-ffmpeg
python camera_recorder.py
```

Next time:

```sh
source .venv/bin/activate
python camera_recorder.py
```

### Windows

In PowerShell or Command Prompt:

```bat
py -m venv .venv
.venv\Scripts\python -m pip install imageio-ffmpeg
.venv\Scripts\python camera_recorder.py
```

Next time, run only the last line.

If you already have ffmpeg on your PATH, you can skip the install step and run the script directly.

## First use

1. Prepare the camera. For CP Plus ezyKam+ cameras, in the ezyKam+ app open the camera, tap the three dots, then **Device settings** > **Onvif**. Switch it on, set a password, and note the camera's IP address.
2. Run the script. The page opens in your browser; if it does not, go to `http://127.0.0.1:8765`.
3. Enter the camera's IP address (for example `192.168.1.20`), the username (`admin` by default), the Onvif password, and the space to use for recordings in GB (100 by default).
4. Press **Find camera**. This can take a minute.
5. Press **Start recording**.

Keep the terminal window open. Press Ctrl+C in it to stop the program. Closing the browser page does not stop recording. If recording was on when the program stopped, it resumes the next time you start it.

## Where files go

Recordings are saved in a folder named `CameraRecordings` in your home folder, with names like `cam_YYYY-MM-DD_HH-MM-SS.mp4`. The same folder holds `settings.json` and a preview image, `live.jpg`.

To use a different folder, set the `CAMERA_RECORDER_FOLDER` environment variable before starting:

```sh
CAMERA_RECORDER_FOLDER="/path/to/folder" python camera_recorder.py
```

```bat
set CAMERA_RECORDER_FOLDER=D:\CameraRecordings
.venv\Scripts\python camera_recorder.py
```

(The second form is for Command Prompt.)

The size limit applies to the clips this program created. When it is exceeded, or less than 3 GB of disk space is free, the oldest clips are deleted permanently. Copy anything you want to keep somewhere else. The page lists the newest 300 clips; older ones remain in the folder.

Set `CAMERA_RECORDER_NO_BROWSER=1` to stop the browser from opening automatically.

## Troubleshooting

| Message | What to do |
| --- | --- |
| `One more step is needed.` | ffmpeg was not found. Run the `pip install imageio-ffmpeg` command shown, then start again. |
| `Camera Recorder seems to be running already` | Port 8765 is in use. Open `http://127.0.0.1:8765`, or stop the other copy or program using the port. |
| `The camera answered but refused the login.` | Use the password set on the camera's Onvif screen, not your app account password. |
| `The camera answered, but none of the known video addresses worked.` | See the details below the message. This camera may use a video address the program does not know. |
| `The camera isn't offering video on this network.` | Check the IP address, check that Onvif is on, and check that the computer and camera are on the same network. On macOS, also see below. Some cameras may not allow this kind of recording at all. |
| `No video arriving, reconnecting` or `Camera disconnected, trying again` | Check the camera's power and Wi-Fi signal. Check that its IP address has not changed; if it has, enter the new one and press **Find camera**. The terminal may show the last ffmpeg error. |
| `Paused: the laptop's disk is almost full` | Free some disk space. |
| `Live video is unavailable right now` | The page shows still pictures instead, while recording is on, and tries live video again later. |
| `This browser can't play this clip.` | Open the file from the recordings folder with VLC. |
| `The camera refused the login for moving.` or `The camera didn't move` | Check the Onvif password, then press **Find camera** again. |
| `The program is not running` | Start the script again. |

**macOS Local Network permission:** if the camera cannot be reached even though the address is correct, open **System Settings** > **Privacy & Security** > **Local Network** and allow **Terminal** (or whichever app you run the script from). Then quit and reopen that app.

A fixed IP address for the camera (a DHCP reservation in your router) avoids the address changing.

## Security notes

- The page listens only on `127.0.0.1`, so other devices cannot open it. It has no login of its own, so treat it as open to anyone who can use this computer.
- The camera password is stored **unencrypted** in `settings.json` in the recordings folder. Do not share that file or put the recordings folder somewhere others can read it.
- The password is also passed to ffmpeg as part of the camera address, so it is visible in the computer's local process list while ffmpeg runs.
- Video from the camera (RTSP) is not encrypted on your local network.
- Never forward the camera's ports to the internet.

## Limits

- One camera.
- No motion detection.
- No access from a phone or another computer.
- There are gaps in the recording when the camera or Wi-Fi drops.
- Closing a laptop lid or shutting the computer down can stop recording.

## Licence

CamKeep is open source under the [MIT License](LICENSE).
