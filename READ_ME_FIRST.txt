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
