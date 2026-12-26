"""显式准备运营页面静态依赖。再次运行只核对已安装文件，不修改它们。"""
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.request import urlopen


ROOT = Path(__file__).resolve().parents[1]
DEST = ROOT / 'static' / 'analysis-vendor'
MANIFEST = Path(__file__).with_name('analysis-assets.json')


def prepare():
    assets = json.loads(MANIFEST.read_text(encoding='utf-8'))
    existing = DEST.is_dir()
    with TemporaryDirectory(dir=ROOT) as tmp:
        folder = DEST if existing else Path(tmp) / 'assets'

        def check(name):
            path = folder / name
            if Path(name).is_absolute() or '..' in Path(name).parts:
                raise ValueError('无效资源路径')
            if existing:
                data = path.read_bytes()
            else:
                with urlopen('https://cdn.jsdelivr.net/npm/' + name, timeout=40) as response:
                    data = response.read(8 * 1024 * 1024)
            if sha256(data).hexdigest() != assets[name]:
                raise ValueError(f'校验失败，请核实资源版本和来源。文件为 {name}')
            if not existing:
                path.parent.mkdir(exist_ok=True, parents=True)
                path.write_bytes(data)

        with ThreadPoolExecutor(max_workers=4) as executor:
            list(executor.map(check, assets))
        if not existing:
            folder.rename(DEST)
    print(f'运营页面共 {len(assets)} 份本机资源已校验。')


if __name__ == '__main__':
    prepare()
