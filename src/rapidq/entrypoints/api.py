from mangum import Mangum

from rapidq.api.main import app

handler = Mangum(app, lifespan="off")
