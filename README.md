# Melvin Downloader browser extension (Chrome / Edge / Brave / Firefox)

1. Start Melvin Downloader (it listens on 127.0.0.1:9614).
2. Chrome / Edge / Brave: open chrome://extensions (edge://extensions), turn on Developer mode,
   click "Load unpacked", choose this folder.
   Firefox: about:debugging#/runtime/this-firefox -> "Load Temporary Add-on" -> pick manifest.json
   (Firefox may ask you to allow access to all sites so cookies can be forwarded).
3. Right-click any link / video / image -> "Download with Melvin Downloader".
4. Normal browser downloads are captured automatically. Click the toolbar icon to toggle
   capture ON / OFF. If Melvin isn't running, the browser downloads normally.

Cookies and the referrer are forwarded, so logged-in downloads work. They are kept in memory only
and are not saved to disk by Melvin Downloader.

Security: the app's local server only accepts requests from browser extensions, never from websites.
