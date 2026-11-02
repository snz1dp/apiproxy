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

from openaiproxy.api.v1.completions import router as completions_router
from openaiproxy.api.v1.audio import router as audio_router
from openaiproxy.api.v1.models import router as models_router
from openaiproxy.api.v1.embeddings import router as embeddings_router
from openaiproxy.api.v1.images import router as images_router
from openaiproxy.api.v1.imagegen import router as imagegen_router
from openaiproxy.api.v1.responses import router as responses_router
from openaiproxy.api.v1.rerank import router as rerank_router
from openaiproxy.api.v1.decisions import router as decisions_router
from openaiproxy.api.v1.anthropic import router as anthropic_router
from openaiproxy.api.v1.videos import router as videos_router

__all__ = [
    "completions_router",
    "audio_router",
    "responses_router",
    "embeddings_router",
    "images_router",
    "imagegen_router",
    "videos_router",
    "rerank_router",
    "decisions_router",
    "models_router",
    "anthropic_router",
]
