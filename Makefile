WORKER ?= data
BUILD_DIR := build/rapidq-$(WORKER)
ZIP := build/rapidq-$(WORKER).zip

# One zip per worker type (make lambda-zip WORKER=documents) with only that worker's group; manylinux_2_34 matches the python3.13 runtime (Amazon Linux 2023)
.PHONY: lambda-zip
lambda-zip:
	rm -rf $(BUILD_DIR) $(ZIP)
	mkdir -p $(BUILD_DIR)
	uv export --frozen --no-default-groups --group $(WORKER) --no-emit-project --no-hashes --quiet -o $(BUILD_DIR)/requirements.txt
	# The python3.13 Lambda runtime already ships boto3, so leave the SDK out of the zip
	grep -vE '^(boto3|botocore|s3transfer|jmespath)==' $(BUILD_DIR)/requirements.txt > $(BUILD_DIR)/req.txt && mv $(BUILD_DIR)/req.txt $(BUILD_DIR)/requirements.txt
	uv pip install --quiet --target $(BUILD_DIR) --python-platform aarch64-manylinux_2_34 --python-version 3.13 --only-binary :all: -r $(BUILD_DIR)/requirements.txt
	rsync -a --exclude __pycache__ src/rapidq $(BUILD_DIR)/
	rm $(BUILD_DIR)/requirements.txt
	cd $(BUILD_DIR) && zip -qr9 ../rapidq-$(WORKER).zip . -x '*.pyc' '*/__pycache__/*'
	@du -h $(ZIP)
