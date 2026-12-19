from buldoz.providers import fake

b = fake.Composite("b", name="b-1")
b.set_lifecycle(transition_default_minimum_object_size="all_storage_classes_128K")
