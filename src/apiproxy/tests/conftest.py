# /*********************************************
#                    _ooOoo_
#                   o8888888o
#                   88" . "88
#                   (| -_- |)
#                   O\  =  /O
#                ____/`---'\____
#              .'  \\|     |//  `.
#             /  \\|||  :  |||//  \
#            /  _||||| -:- |||||-  \
#            |   | \\\  -  /// |   |
#            | \_|  ''\---/''  |   |
#            \  .-\__  `-`  ___/-. /
#          ___`. .'  /--.--\  `. . __
#       ."" '<  `.___\_<|>_/___.'  >'"".
#      | | :  `- \`.;`\ _ /`;.`/ - ` : | |
#      \  \ `-.   \_ __\ /__ _/   .-` /  /
# ======`-.____`-.___\_____/___.-`____.-'======
#                    `=---='

# ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
#            佛祖保佑       永无BUG
#            心外无法       法外无心
#            三宝弟子       三德子宏愿
# *********************************************/

import asyncio
import os
import sys
from urllib.parse import urlsplit, urlunsplit

import pytest
from openaiproxy.services.utils import initialize_services
from openaiproxy.utils.async_helpers import run_until_complete
from typing import AsyncGenerator
from sqlmodel.ext.asyncio.session import AsyncSession
from openaiproxy.services.deps import get_db_service
from openaiproxy.services.database.service import DatabaseService

TEST_DATABASE_NAME = "apiproxy_test"

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())


def force_test_database() -> str | None:
    """把数据库地址的数据库名强制替换为测试库，返回替换后的地址。"""
    database_url = os.environ.get("APIPROXY_DATABASE_URL")
    if not database_url or urlsplit(database_url).scheme.startswith("sqlite"):
        return database_url
    parts = urlsplit(database_url)
    database_url = urlunsplit(parts._replace(path="/" + TEST_DATABASE_NAME))
    os.environ["APIPROXY_DATABASE_URL"] = database_url
    return database_url


@pytest.fixture(scope="session", autouse=True)
def initialize_test():
    force_test_database()
    run_until_complete(initialize_services())

@pytest.fixture(scope="function")
async def session() -> AsyncGenerator[AsyncSession, None]:
    db_service: DatabaseService = get_db_service()
    async with db_service.with_async_session() as session:
        yield session
