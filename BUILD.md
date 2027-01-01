# Building RyzenBoost.exe

With Python 3.12 or newer on Windows, in this folder:

```
pip install pyinstaller
pyinstaller --onefile --windowed --uac-admin --name RyzenBoost --icon icon.ico --add-data "modules;modules" boost_app.py
```

The result is `dist\RyzenBoost.exe`. `renoir_boost.py` is the engine and also runs on its own from an administrator terminal: `py renoir_boost.py --help`. `gpu_tune.py` is the part for the RTX 3060.
