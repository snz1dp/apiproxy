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

# Router for base api
from fastapi import APIRouter

from openaiproxy.api.v1 import (
    anthropic_router,
    audio_router,
    completions_router,
    decisions_router,
    embeddings_router,
    imagegen_router,
    images_router,
    rerank_router,
    models_router,
    responses_router,
    videos_router,
)

v1_router = APIRouter(
    prefix="/v1",
)

v1_router.include_router(completions_router)
v1_router.include_router(audio_router)
v1_router.include_router(responses_router)
v1_router.include_router(embeddings_router)
v1_router.include_router(images_router)
v1_router.include_router(imagegen_router)
v1_router.include_router(videos_router)
v1_router.include_router(rerank_router)
v1_router.include_router(decisions_router)
v1_router.include_router(models_router)
v1_router.include_router(anthropic_router)
