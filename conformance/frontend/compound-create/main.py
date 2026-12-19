from buldoz.providers import fake

only = fake.Composite("only-add", name="only-add")
only.add_lifecycle_rule(id="first", status="Enabled")

later = fake.Composite("set-then-add", name="set-then-add")
later.set_lifecycle(transition_default_minimum_object_size="all_storage_classes_128K")
later.add_lifecycle_rule(id="first", status="Enabled")
