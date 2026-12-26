FROM python:3.11-slim

WORKDIR /app

# Устанавливаем системные SSL-сертификаты — нужны для HTTPS-запросов к MAX API.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates \
    && update-ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Настройки SSL и pip.
ENV SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt \
    REQUESTS_CA_BUNDLE=/etc/ssl/certs/ca-certificates.crt \
    PIP_DEFAULT_TIMEOUT=120 \
    PIP_RETRIES=10

COPY requirements.txt requirements.txt

# Очищаем BOM и невидимые символы из requirements.txt.
RUN sed -i 's/^\xEF\xBB\xBF//' requirements.txt 2>/dev/null || true && \
    sed -i 's/^\xFF\xFE//' requirements.txt 2>/dev/null || true && \
    sed -i 's/^\xFE\xFF//' requirements.txt 2>/dev/null || true && \
    tr -d '\r\0' < requirements.txt > requirements.txt.tmp && mv requirements.txt.tmp requirements.txt 2>/dev/null || true

# Проверяем, что requirements.txt скопирован.
RUN cat requirements.txt && echo '--- Requirements.txt содержимое выше ---'

# Устанавливаем зависимости из requirements.txt.
# Пропускаем aiogram, если он указан: для него при необходимости можно задать отдельную версию.
RUN set -e && \
    pip_install_retry() { \
        pkg="$1"; attempt=1; \
        while [ "$attempt" -le 3 ]; do \
            if pip install --no-cache-dir "$pkg"; then return 0; fi; \
            echo "WARNING: pip install failed for $pkg (attempt $attempt/3), retry in 10s..."; \
            attempt=$((attempt + 1)); \
            [ "$attempt" -le 3 ] && sleep 10; \
        done; \
        return 1; \
    } && \
    echo 'Начинаем установку зависимостей из requirements.txt...' && \
    if [ ! -f requirements.txt ] || [ ! -s requirements.txt ]; then \
        echo 'WARNING: requirements.txt пуст или не существует'; \
    else \
        while IFS= read -r line || [ -n "$line" ]; do \
            [ -z "$line" ] && continue; \
            line=$(echo "$line" | sed 's/^\xEF\xBB\xBF//' | sed 's/^\xFF\xFE//' | sed 's/^\xFE\xFF//' | tr -d '\r\0' | sed 's/^[[:space:]]*//;s/[[:space:]]*$//'); \
            [ -z "$line" ] && continue; \
            case "$line" in \
              \#*) continue ;; \
            esac; \
            echo "=== Устанавливаем: $line ===" && \
            if echo "$line" | grep -qiE '^(sqlite3|json|os|sys|time|datetime|re|random|math|logging|asyncio|collections|itertools|functools|operator|pathlib|urllib|http|socket|ssl|hashlib|base64|uuid|threading|multiprocessing|queue|concurrent|subprocess|shutil|tempfile|pickle|copy|weakref|gc|ctypes|struct|array|binascii|codecs|encodings|locale|gettext|argparse|configparser|csv|io|textwrap|string|unicodedata|readline|rlcompleter)$'; then \
                echo "Пропускаем встроенный модуль Python: $line"; \
                continue; \
            fi && \
            if echo "$line" | grep -qiE '(python-dotenv|tgcrypto).*=='; then \
                if ! pip_install_retry "$line"; then \
                    echo "WARNING: Не удалось установить $line; пробуем без версии"; \
                    pkg_name=$(echo "$line" | sed 's/[<>=!].*//' | xargs); \
                    pip_install_retry "$pkg_name" || echo "WARNING: Не удалось установить $pkg_name"; \
                else \
                    echo "Успешно установлен: $line"; \
                fi; \
            else \
                if ! pip_install_retry "$line"; then \
                    echo "ERROR: Не удалось установить $line" && exit 1; \
                else \
                    echo "Успешно установлен: $line"; \
                fi; \
            fi; \
        done < requirements.txt; \
    fi && \
    echo 'Установка завершена' && \
    echo '=== Проверка установленных пакетов ===' && \
    (pip list 2>/dev/null | grep -E '(aiogram|dotenv|telegram|requests|supabase)' || echo 'WARNING: Некоторые модули не найдены') && \
    echo '=== Проверка python-dotenv ===' && \
    (pip show python-dotenv >/dev/null 2>&1 && echo 'python-dotenv установлен' || echo 'python-dotenv НЕ установлен')

RUN pip cache purge || true

# Дополнительная проверка python-dotenv.
RUN python -c 'import dotenv' 2>/dev/null || (pip install --no-cache-dir 'python-dotenv>=1.0.0' && echo 'python-dotenv установлен автоматически')

# Копируем код приложения.
COPY . .

# Директория для постоянных данных.
ENV DATA_DIR=/app/data
RUN mkdir -p /app/data && chmod 777 /app/data
RUN chown -R 1000:1000 /app/data 2>/dev/null || true

# Запуск FastAPI-приложения.
CMD ["python", "max_gif_bot.py"]
