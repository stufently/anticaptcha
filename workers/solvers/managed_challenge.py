"""Cloudflare Managed Challenge solver.

Managed challenge отличается от Turnstile:
- Нет site_key (нет data-sitekey на странице)
- Нет видимого виджета капчи
- Это JavaScript challenge, который выполняется автоматически
- Может требовать прохождения через реальный браузер с правильным fingerprint

Решение: использовать playwright с stealth-плагинами и прокси.
"""

import asyncio
from typing import Dict, Any, Optional

try:
    from workers.solvers.base import BaseSolver, CAPTCHAType
except ImportError:
    class BaseSolver:
        pass
    class CAPTCHAType:
        CLOUDFLARE_MANAGED = "cloudflare_managed"


class CloudflareManagedSolver(BaseSolver):
    """
    Solver for Cloudflare Managed Challenge.
    
    Managed challenge — это JavaScript challenge, который:
    - Выполняется автоматически при правильном fingerprint
    - Может требовать реальный браузер (не headless)
    - Привязан к IP и TLS fingerprint
    """

    def __init__(self):
        super().__init__()
        self.type = CAPTCHAType.CLOUDFLARE_MANAGED

    async def detect(self, page) -> bool:
        """Check if Cloudflare managed challenge is present"""
        # Признаки managed challenge:
        # - Title "Just a moment..."
        # - cf_chl в HTML
        # - Нет data-sitekey (это не Turnstile)
        title = await page.title()
        content = await page.content()
        
        is_challenge = "moment" in title.lower() or "challenge" in title.lower()
        has_cf_chl = "cf_chl" in content.lower()
        has_sitekey = "data-sitekey" in content
        
        return is_challenge and has_cf_chl and not has_sitekey

    async def solve(self, page, **kwargs) -> Dict[str, Any]:
        """
        Solve Cloudflare managed challenge.
        
        Стратегия:
        1. Ждать автоматического прохождения (обычно 5-30 с)
        2. Если не прошло — попробовать перезагрузку
        3. Извлечь cookies (cf_clearance)
        
        Args:
            page: Playwright page object
            timeout: максимальное время ожидания (default 120s)
        
        Returns:
            Dict с cookies и статусом
        """
        timeout = kwargs.get("timeout", 120)
        
        print("🔍 Solving Cloudflare Managed Challenge...")
        
        # Ждём прохождения challenge
        start = asyncio.get_event_loop().time()
        while asyncio.get_event_loop().time() - start < timeout:
            title = await page.title()
            
            # Challenge пройден
            if "moment" not in title.lower() and "challenge" not in title.lower():
                elapsed = asyncio.get_event_loop().time() - start
                print(f"✅ Challenge solved in {elapsed:.1f}s")
                
                # Извлекаем cookies
                cookies = await page.context.cookies()
                cf_cookies = {
                    c["name"]: c["value"]
                    for c in cookies
                    if "cf" in c["name"].lower() or "check-you" in c.get("domain", "")
                }
                
                return {
                    "success": True,
                    "cookies": cf_cookies,
                    "elapsed": elapsed,
                }
            
            await asyncio.sleep(2)
        
        # Timeout
        print(f"❌ Timeout after {timeout}s")
        return {
            "success": False,
            "error": f"Timeout after {timeout}s",
        }

    async def extract_cookies(self, page) -> Dict[str, str]:
        """Извлечь cookies после прохождения challenge"""
        cookies = await page.context.cookies()
        return {
            c["name"]: c["value"]
            for c in cookies
            if "check-you" in c.get("domain", "") or "cf" in c["name"].lower()
        }
