# Kanji Slideshow  
Automatic learning kanji through a wallpaper slideshow. An example is below.  

![Example](./JLPT-N2-SAMPLE/JLPT_N2-SAMPLE_00007.png)

# Required packages
This package requires the following Python packages:
- Pillow
- playwright

Optional: `python3-tk` or `xrandr`, to detect the screen size for `--screen` on X11.

# Generate images  

The kanji lists are in a git submodule. Get them once after cloning:

```bash
git submodule update --init
```

Then generate the images (`kanji_n2.csv` is found in `vendor/kanji-data/kanji/`; your own CSV file works too):

```bash
python3 generate_kanji_images.py kanji_n2.csv # for N2
```

To generate images that match your screen resolution:

```bash
python3 generate_kanji_images.py --screen kanji_n2.csv
```

Or specify a custom size:

```bash
python3 generate_kanji_images.py --width 2560 --height 1440 kanji_n2.csv
```
If run without CSV file, it will generate images for all JLPT levels (N5 to N1):

```bash
python3 generate_kanji_images.py
```
Each card shows the three most common words for the kanji, counted in the example sentences of the submodule.

Optional flags: `--sentence` adds the example sentence (hidden by default), `--pitch-accent` adds the pitch-accent number (·N) after compound readings, and `--jobs N` limits how many images are drawn at the same time (default: all CPU cores).

# Use as a slideshow
Use Shotwell to set a wallpaper slideshow. Information is given [here](https://bagustris.blogspot.com/2020/12/belajar-kanji-otomatis-lewat-wallpaper.html) (In Indonesian language, right click translate to English).

To scale the image properly, use the following command:  

```bash
gsettings set org.gnome.desktop.background picture-options "scaled"
```

# Use as a flash card   
Just use your **image viewer** app inside one of the folders (e.g., JLPT-N5) and use left and right arrow to move from one kanji image to the next ones. For command line (linux) use `eog` (Eye of Gnome) or `feh` (Fast and light image viewer). For example:  

```bash
eog JLPT-N5
```

