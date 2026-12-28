import asyncio
import asyncpg
import json
import base64
import os

async def main():
    db_url = os.environ.get('DATABASE_URL', '')
    if not db_url:
        raise RuntimeError('DATABASE_URL 환경변수가 설정되지 않았습니다')
    conn = await asyncpg.connect(db_url)
    row = await conn.fetchrow(
        "SELECT attachments FROM chat_messages WHERE id = $1",
        'ed6e5642-2213-4863-9243-85a7b8e8bc9c'
    )
    attachments = json.loads(row['attachments'])
    b64 = attachments[0]['base64']
    img_data = base64.b64decode(b64)
    with open('/tmp/kakaotalk_photo.jpg', 'wb') as f:
        f.write(img_data)
    print(f'saved {len(img_data)} bytes')
    await conn.close()

asyncio.run(main())
