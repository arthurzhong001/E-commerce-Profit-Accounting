"""Let the user prepare the task profile in ordinary Chrome before any collector connects."""
import os
import shutil
import subprocess
from pathlib import Path

from ..browser_process import ensure_profile_owner
from ..recovery import FileLease


def prepare_manual_profile(config,url):
    profile=Path(config['profile_dir']).resolve()
    executable=config.get('executable_path')
    if not executable:
        if config.get('channel','chrome') not in ('chrome','msedge'):
            raise ValueError('Manual preparation needs an installed Chrome/Edge executable')
        edge=config.get('channel')=='msedge'
        part='Microsoft/Edge/Application/msedge.exe' if edge else 'Google/Chrome/Application/chrome.exe'
        candidates=[Path(os.environ.get(name,''))/part for name in ('PROGRAMFILES','PROGRAMFILES(X86)','LOCALAPPDATA')]
        executable=next((str(p) for p in candidates if p.is_file()),None) or shutil.which('msedge' if edge else 'google-chrome')
    if not executable or not Path(executable).is_file():raise ValueError('Set executable_path to installed Chrome/Edge')
    with FileLease(profile.with_suffix('.lock')):
        ensure_profile_owner(profile)
        profile.mkdir(parents=True,exist_ok=True)
        command=[str(executable),'--user-data-dir='+str(profile),'--no-first-run',
                 '--no-default-browser-check','--disable-background-mode','--new-window',url]
        print('已打开普通浏览器的项目专用窗口，采集器尚未连接。',flush=True)
        print('请手动处理登录/验证；看到指定商品后，关闭这个专用窗口的全部标签页，程序才会继续。',flush=True)
        process=subprocess.Popen(command,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        code=process.wait()
        if code:raise ValueError('Dedicated browser closed with code '+str(code))
    print('专用窗口已关闭；商品会话仍需由实际采集检查。',flush=True)
