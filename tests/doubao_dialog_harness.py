"""独立进程中的本地豆包登录布局测试，不请求外部页面。"""
import asyncio
import sys
from pathlib import Path

from patchright.async_api import async_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from dola_pool.identity import doubao_login


async def run():
    async with async_playwright() as pw:
        if not Path(pw.chromium.executable_path).exists():
            raise SystemExit(77)
        browser = await pw.chromium.launch(headless=True)
        page = await browser.new_page()
        # 首屏 HTML 已返回，延迟脚本仍未完成时也要开始等待登录入口。
        release = asyncio.Event()

        async def respond(route):
            if route.request.resource_type == "script":
                await release.wait()
                await route.fulfill(content_type="application/javascript", body="")
            else:
                await route.fulfill(content_type="text/html",
                                    body='<script defer src="/slow.js"></script><main>加载中</main>')

        await page.route("**/*", respond)
        await asyncio.wait_for(doubao_login._open_login(page, print, via_proxy=False), timeout=4)
        release.set()
        await page.wait_for_load_state("domcontentloaded", timeout=4000)
        await page.set_content('<main>有什么我能帮你的吗？</main>')
        assert not await doubao_login._try_login_dialog(page, click_login=True)
        await page.set_content("""
            <button data-testid="to_login_button" onclick="document.querySelector('section').hidden=false">登录</button>
            <div role="dialog" style="position:fixed;inset:0">下载电脑版
              <button aria-label="关闭" onclick="this.parentElement.remove()">×</button>
            </div>
            <section role="dialog" data-testid="login_content" hidden>手机号登录
              <div data-testid="qrcode_image" hidden>隐藏占位</div>
              <div data-testid="qrcode_switcher" style="width:56px;height:56px;clip-path:polygon(0 0,100% 0,100% 100%)"
                onclick="this.nextElementSibling.hidden=false"></div>
              <div data-testid="qrcode_image" hidden style="width:160px;height:160px;background:#fff;border:4px solid #000">扫码登录</div>
            </section>
        """)
        assert await doubao_login._try_login_dialog(page, click_login=True)
        assert await page.get_by_text("扫码登录").is_visible()
        assert not await page.get_by_text("下载电脑版").is_visible()
        png = await doubao_login._capture_qr_image(page)
        assert png and png.startswith(b"\x89PNG\r\n\x1a\n")
        await browser.close()


if __name__ == "__main__":
    asyncio.run(run())
