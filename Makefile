BUILD_DIR := build/rapidq-lambda
ZIP := build/rapidq-lambda.zip

# One zip for every rapidq Lambda (worker, maintenance) for console upload; manylinux_2_34 matches the python3.13 runtime (Amazon Linux 2023)
.PHONY: lambda-zip
lambda-zip:
	rm -rf $(BUILD_DIR) $(ZIP)
	mkdir -p $(BUILD_DIR)
	uv export --frozen --no-dev --no-emit-project --no-hashes --quiet -o $(BUILD_DIR)/requirements.txt
	uv pip install --quiet --target $(BUILD_DIR) --python-platform aarch64-manylinux_2_34 --python-version 3.13 --only-binary :all: -r $(BUILD_DIR)/requirements.txt
	rsync -a --exclude __pycache__ src/rapidq $(BUILD_DIR)/
	rm $(BUILD_DIR)/requirements.txt
	cd $(BUILD_DIR) && zip -qr9 ../rapidq-lambda.zip . -x '*.pyc' '*/__pycache__/*'
	@du -h $(ZIP)
