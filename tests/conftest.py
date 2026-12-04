import pytest_asyncio

from ua_alerts import db as dbm


@pytest_asyncio.fixture
async def db():
    conn = await dbm.connect(":memory:")
    yield conn
    await conn.close()
