# Ryzen Boost

**[Download RyzenBoost.exe](https://github.com/kanatoly/ryzen-boost/raw/main/RyzenBoost.exe)** (Windows, 11 MB, nothing to install or unzip)

Faster ramp-up and higher sustained speed for three chips:

- Ryzen 7 PRO 4750U (laptop, tuned on a ThinkPad X13)
- Ryzen 7 5800H (laptop)
- Ryzen 5 5600G (desktop)

The program recognizes the chip by itself and refuses to run on any other.

## Read first

- **How well tested it is:** the 4750U settings have been used on a real X13. The 5800H and 5600G settings, and everything for the RTX 3060, have only been tested on a simulated computer. Go through the first run below on each new computer.
- More power means more heat, noise and wear, and may affect your warranty.
- Nothing is written to the BIOS. A restart brings stock settings back, unless "Start with Windows" is on.

## First run

1. [Download RyzenBoost.exe](https://github.com/kanatoly/ryzen-boost/raw/main/RyzenBoost.exe) and open it. It asks for administrator rights, which changing power limits needs. Windows may say "Windows protected your PC", because the program isn't signed. If you're happy to run it: More info > Run anyway.
2. On a computer that has never run it, click **Install driver (PawnIO)**, then restart the program. Some game anti-cheats block this driver (FACEIT is one).
3. Click **Check this computer**. Every line should say `ok`.
4. Click **Measure stock speed** (about 4 minutes, close other programs).
5. Click **Turn on**, use the computer for a while, then click **Measure boosted speed**.
6. If you're happy with it, tick **Start with Windows**.

Closing the window leaves the boost running. **Turn off** stops it and restores stock settings.

Use only one tuning program at a time. Close Ryzen Master, G-Helper, MSI Afterburner, Armoury Crate profiles, TPFanControl and the like.

## Settings

| | Normal: boost / sustained | Maximum: boost / sustained |
|---|---|---|
| 4750U | 45 W / 25 W | 50 W / 30 W |
| 5800H | 80 W / 65 W | 100 W / 80 W |
| 5600G | 105 W / 105 W | 125 W / 125 W |

- All are held at 95 °C or below by the chip itself. Boost and sustained limits that are already higher in your computer are kept.
- **These go beyond AMD's ratings:** 5800H (up to 54 W, though some laptop makers go higher), 5600G (88 W), and 4750U on Maximum (25 W).
- **5600G:** Maximum needs a decent motherboard and cooler. On a basic board, stay on Normal.
- **5800H:** use the full-size charger.

**Full-speed fan** is only offered on ThinkPads. Other computers keep their own fan control, because there is no safe common way to take it over. Set a more aggressive fan curve in the BIOS or the maker's app.

**Undervolt** gives the cores a little less voltage, so they run cooler and hold higher clocks at the same power. Not every chip allows it, so it stays locked until you've run the test:

1. Save your work, plug in the charger and close other programs.
2. Click **Test undervolt** (about 4 minutes). It tries three levels up to the value you have set, or 15 if that's higher, and shows for each:
   - **speed** at the same power. It should go up.
   - **voltage at the same clock**, in millivolts below stock. This is the real proof. Undervolting also raises the clock, which needs more voltage, so simply comparing voltages would hide the drop.

   At the end it runs each core alone at full clock and checks its results, because too much undervolt usually fails there first.
3. If it works, set 5, apply, and use the computer normally for a day, including idle time and sleep.
4. Go up in steps of 5, or smaller. If it freezes, restarts or programs crash, go back by 5 or more.

**More than 25 on the 4750U:** set 25, apply, and run the test again. If the voltage still drops at 25, the menu unlocks up to 40. The 5800H and 5600G stop at 30.

**When to stop**, even without a crash: the test says a level is slower than stock, or that it does no more than the level before. The voltages are the chip's own readings, not an outside measurement.

While the boost is on, the undervolt is sent again every 10 seconds, and at once after sleep, after plugging or unplugging the charger, or when the firmware changes the limits. Owners of the 4800H, a close relative of the 4750U, report shutdowns anywhere from -25 to -32.

If Windows crashes while undervolted, the program turns the undervolt off at its next start. If you've already set Curve Optimizer in the BIOS, leave this at 0, because the two overwrite each other.

## Undervolt for the laptop RTX 3060

Shown only if the computer has an "RTX 3060 Laptop GPU". NVIDIA has no voltage setting, so this uses two others that add up to one:

- **The offset (+MHz)** moves the card's voltage curve, so it reaches the same clock with less voltage.
- **The clock limit** keeps the card from using that to go even higher. Lower means cooler and quieter, higher means faster.

1. Save your work, plug in the charger, close games and MSI Afterburner.
2. Leave the limit at 1800 and click **Test GPU undervolt** (about 2 minutes). It compares voltage and power with stock at the same clock, and checks the card's results for errors.
3. If it works, set +60, apply, and play for a few days.
4. Go up by 15 or 30 at a time. If a game crashes, the picture flickers or the screen goes black for a moment, go back by 30.

The menu goes up to +150. To unlock up to +225, apply +150 and run the test again. A clock limit above the one you tested needs a new test. Passing the test doesn't prove that every game is stable.

It is applied when the boost starts, after sleep and when you plug in the charger. Otherwise the program leaves the card alone so that it can sleep and save battery. If Windows has to restart the graphics driver (checked every 5 minutes) or crashes, the graphics undervolt turns itself off. **Turn off** or a restart brings stock back.

## Start with Windows

Ticking the box copies the program to `C:\Program Files\Ryzen Boost` and adds a scheduled task called "Ryzen Boost" that starts it hidden when you sign in. Unticking removes the task, and also the copy if the boost is off. To update, open the newer .exe, click **Turn off**, then **Turn on**.

## What it does while running

- **Ready:** full power is unlocked, so a load gets it at once. Unlocked power isn't used power.
- **Low power (4750U only):** after 2 minutes without keyboard or mouse, if nothing is running. Your first touch ends it.
- **Boosting:** on ThinkPads the fan goes to full speed at 75 °C under load, or at 85 °C with any load. As soon as the chip is below 65 °C, the laptop's own quieter fan control takes over again.
- **On battery:** stock power limits, but no boost delay on the laptops.

Safety: it goes back to stock limits for a minute at 100 °C, steps itself down if the chip's emergency throttling kicks in, and stops if it can't read the temperature.

## If it isn't faster

The log at the bottom of the window ends each load line with what is holding the chip back:

- **chip temperature:** cooling is the limit.
- **sustained, boost or long-term power limit:** try Maximum.
- **peak or sustained current limit:** this protects the power circuitry, so the program leaves it alone. On a 5600G, use Precision Boost Overdrive in the BIOS instead.
- **none of the visible limits:** the chip is already at its top clock. Common on the 5600G.
- **"These limits won't stick":** the maker has locked them. Some 5800H laptops do this. Pick the highest performance mode in the maker's app.

## Files

- `RyzenBoost.exe`: the ready-made program
- `boost_app.py`: the menu, and what runs in the background
- `renoir_boost.py`: the engine for the processor and fan
- `gpu_tune.py`: the undervolt for the RTX 3060
- `modules`: signed PawnIO modules
- [BUILD.md](BUILD.md): how to build the .exe yourself
- Settings and log on your computer: `C:\ProgramData\renoir-boost`

## License

The code is under the [MIT license](LICENSE). The signed modules in `modules`, which are also inside the .exe, are not part of that: one power module and two fan modules from [PawnIO.Modules 0.2.12](https://github.com/namazso/PawnIO.Modules/releases/tag/0.2.12), unmodified, under the [LGPL 2.1](modules/COPYING.txt).

## Contributors

- [kanatoly](https://github.com/kanatoly): idea, direction and testing on a real ThinkPad X13
- [Claude](https://claude.ai) (Anthropic): code and documentation
