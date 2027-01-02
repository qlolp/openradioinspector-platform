# Переход выпускного контура на `openradioinspector-platform`

Актуальный исходный репозиторий — `qlolp/openradioinspector-platform`. Прежние `qlolp/openradioinspector-app` и `qlolp/openradioinspector` остаются историческими источниками кода, PR, Actions и стендовых доказательств. Их ссылки в архивных протоколах не переписываются.

## Что перенесено в исходниках

- `tools/release/repository_settings.py` задаёт `REPOSITORY = "qlolp/openradioinspector-platform"`. `publish_release.py`, `storefront.py` и `play_distribution.py` используют эту единую политику.
- `pyproject.toml` содержит ссылки Homepage, Documentation и Issues только на `openradioinspector-platform`.
- Проверка trusted publication в `tests/test_release_storefront.py` использует политику, а не отдельное устаревшее имя репозитория.
- `tests/test_platform_repository_identity.py` предотвращает возврат прежнего имени в эти файлы.

## Обязательные действия перед выпуском

Следующие изменения не выполняются простым merge этого документа и требуют отдельной проверки владельца.

1. В шести workflow заменить разрешённый репозиторий на `qlolp/openradioinspector-platform`: `signed-candidates.yml`, `review-release-evidence.yml`, `promote-release.yml`, `android-field-bundle.yml`, `android-field-release.yml`, `storefront-release.yml`. В последнем также заменить allowlist GitHub App с `repositories: openradioinspector-app` на `repositories: openradioinspector-platform`.
2. Отдельно обновить `field-pages.yml`: условие запуска и `FIELD_PAGES_APPROVED_SHA` должны относиться к защищённой `main` нового репозитория. Проверить `azure-pipelines.yml`: GitHub URI и допустимый Azure repository ID должны соответствовать новой площадке, а не прежнему `openradioinspector-app`.
3. Проверить и при необходимости заново применить `python3 tools/release/repository_settings.py --repo qlolp/openradioinspector-platform --reviewer "$REVIEWER" --apply`. Отдельно убедиться, что `main` и `release/0.4.0` защищены, обязательные проверки актуальны, запланированные теги неизменяемы, а девять release environments имеют правильные branch allowlists и reviewers.
4. Выдать GitHub App доступ к `openradioinspector-platform`, не полагаясь на прежнее разрешение только для `openradioinspector-app`. Секреты в код или журнал не копировать.
5. Обновить внешние OIDC subjects. Например, субъект Windows signing должен иметь вид `repo:qlolp/openradioinspector-platform:environment:release-build-windows`. Пространство SSH-подписи приёмки — `github.com/qlolp/openradioinspector-platform/0.4.0-acceptance/<платформа>`.
6. Проверить, что новые attestation создаются и проверяются с identity `openradioinspector-platform`; старые аттестации остаются доказательствами только своих исходных репозиториев и ревизий.
7. Перед удалением старых репозиториев получить отдельное разрешение владельца, полный приватный архив всех refs и метаданных, успешное тестовое восстановление и подтверждение, что новый контур больше не зависит от старых имён.

## Проверка

```sh
python3 -m unittest \
  tests.test_platform_repository_identity \
  tests.test_release_repository_settings \
  tests.test_release_storefront
```

Успешные синтетические тесты не подтверждают серверные rulesets, environments, OIDC, подпись или аппаратную приёмку. Эти пункты проверяются отдельно на фактической конфигурации и конкретном пакете.
