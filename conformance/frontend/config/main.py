from buldoz import Config, export, get_project, get_stack
from buldoz.providers import fake

c = Config()
flag = "true" if c.get_bool("flag") else "false"
fake.Parent("p", description=f"{get_project()}/{get_stack()}/{c.require('stage')}/{c.get('absent', 'dflt')}"
                              f"/{c.require_int('count') + 1}/{flag}/{Config('fake').require('region')}")
export("password", c.require_secret("db_password"))
