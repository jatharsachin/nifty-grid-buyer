NIFTY ALGO - READ ME FIRST
=========================

This guide is for someone who does not code. You only need to double-click files.


EVERY MORNING, IN THIS ORDER
---------------------------
1. Around 9:00 AM: open OpenAlgo Desktop.
2. Log in to FYERS inside OpenAlgo Desktop.
3. Check that Analyzer Mode is set correctly:
   - ON if you want paper orders (no real money).
   - OFF if you want real orders.
4. Double-click START_HERE.bat.
5. Type 2 and press Enter to start the algo for today in dry-run
   (dry-run places no real orders), or type 3 for Analyzer mode.
6. Keep the black window open while the algo runs.


FYERS LOGIN EXPIRES EVERY DAY
----------------------------
FYERS asks for a fresh login every morning. If the algo says the connection
failed, first do the FYERS login again, then retry.


HOW TO STOP THE ALGO
--------------------
Click the black window and press Ctrl+C on the keyboard.
If Windows asks "Terminate batch job (Y/N)?", type Y and press Enter.


WHAT EACH FILE DOES
-------------------
START_HERE.bat ............ The main menu. Double-click this one.
1_CHECK_CONNECTION.bat .... Checks that the OpenAlgo connection works.
2_START_ALGO_TODAY.bat .... Starts the algo in dry-run. No real orders.
3_START_ANALYZER.bat ...... Starts the algo in Analyzer mode. Paper orders.
4_DOWNLOAD_DATA.bat ....... Downloads historical candles for backtests.
5_RUN_BACKTEST.bat ........ Runs a backtest and opens the report.
6_REPLAY_RECORDED.bat ..... Replays days that were recorded earlier.
7_RUN_TESTS.bat ........... Runs all automated tests.
8_TODAY_SUMMARY.bat ....... Shows today's journal and recorded files.
9_CHECK_INSTRUMENTS.bat ... Checks the NIFTY instrument list. Works on holidays.
EXPORT_TODAY_DATA.bat ..... Zips today's recordings for the Home PC.
IMPORT_OFFICE_DATA.bat .... Imports a ZIP exported on the Office PC.


OFFICE TO HOME DATA TRANSFER
---------------------------
ON THE OFFICE PC (after stopping the algo with Ctrl+C):
1. Double-click START_HERE.bat and choose 10, or run EXPORT_TODAY_DATA.bat.
2. Type YES when asked.
3. A ZIP file appears on the Desktop. Its SHA256 checksum is shown.
4. Copy the ZIP to Google Drive, OneDrive or a USB stick.

ON THE HOME PC:
1. Double-click START_HERE.bat and choose 11, or run IMPORT_OFFICE_DATA.bat.
2. Drag the ZIP into the window and press Enter.
3. Existing recording dates are never overwritten. If a date already
   exists, the import stops and shows both paths.
4. Office journals and logs are stored under runtime\office_imports\
   so the Home PC's own files are never replaced.
CREATE_DESKTOP_SHORTCUT.bat  Puts a "NIFTY Algo" shortcut on your desktop.
READ_ME_FIRST.txt ......... This guide.

Files starting with an underscore, like _bootstrap.bat and _dates.bat, are
internal helpers. Do not double-click them.


IF A RED ERROR APPEARS
---------------------
1. Take a screenshot of the whole window.
2. Do not retry blindly.
3. Send the screenshot to your developer.


IMPORTANT
---------
Dry-run never places orders. It only simulates them.
The first time you run a launcher, it sets up the Python environment.
That can take a few minutes; let it finish.
