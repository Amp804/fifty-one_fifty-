"""Build the repository-owned 5150 Studio icon from simple vector-like shapes."""
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont


def main() -> None:
    size = 256
    image = Image.new('RGBA', (size, size), '#111b1b')
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((7, 7, 248, 248), radius=55, fill='#17392f', outline='#75b89c', width=5)
    draw.rounded_rectangle((31, 31, 225, 225), radius=38, outline='#325c4b', width=2)
    try:
        font = ImageFont.truetype('segoeuib.ttf', 72)
    except OSError:
        font = ImageFont.load_default(size=72)
    draw.text((127, 89), '51', font=font, anchor='mm', fill='#e4f3e7')
    draw.text((127, 167), '50', font=font, anchor='mm', fill='#c9dbb7')
    target = Path(__file__).resolve().parents[1] / 'assets' / '5150_studio.ico'
    target.parent.mkdir(parents=True, exist_ok=True)
    image.save(target, format='ICO', sizes=[(16, 16), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
    print(target)


if __name__ == '__main__':
    main()
