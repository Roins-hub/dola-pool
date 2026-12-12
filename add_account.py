"""保留 python add_account.py 命令入口。"""
import asyncio
import sys

from dola_pool.identity.add_account import main


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception as e:
        print(f"✗ {e}")
        sys.exit(1)
