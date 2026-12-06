import re
import io
import hashlib
import zipfile
import streamlit as st

from pathlib import Path
from difflib import SequenceMatcher


# ============================================================
# PAGE CONFIGURATION
# ============================================================

st.set_page_config(
    page_title="TXT Annotation Checker",
    page_icon="📝",
    layout="wide"
)


# ============================================================
# CONFIGURATION
# ============================================================

STOP_MARKER = "preannotation quality report"

LABEL_PREFIXES = [
    "shopping_basket_full",
    "shopping_basket_empty",
    "p_shopping_bag",
    "hand",
    "obj_c",
    "gun",
    "p_personal",
    "bad_track",
    "hidden_hand",
    "person"
]

TRAILING_PUNCTUATION = ".,;:!?\"'`~)]}》」』】"

FIXED_LABELS = {"face"}
ACTIONS = {"remove", "maintain"}

FUZZY_THRESHOLD = 0.82
MIN_SCORE_DIFFERENCE = 0.06

INTEGER_PATTERN = re.compile(r"[0-9]+\Z")

EDGE_CHARACTERS = (
    " \t\v\f\r\n"
    "\u00a0\u200b\u200c\u200d\u2060\ufeff"
)


# ============================================================
# LABEL VALIDATION
# ============================================================

def is_valid_label(label):

    if label in FIXED_LABELS:
        return True

    match = re.fullmatch(r"(.+)_([0-9]+)", label)

    if match:
        return match.group(1) in LABEL_PREFIXES

    return False


def is_valid_second_field(value):

    return value in ACTIONS or is_valid_label(value)


# ============================================================
# FUZZY SPELLING CORRECTION
# ============================================================

def get_best_match(word, candidates):

    scores = []

    for candidate in candidates:

        score = SequenceMatcher(
            None, word, candidate
        ).ratio()

        scores.append((candidate, score))

    scores.sort(key=lambda x: x[1], reverse=True)

    if not scores:
        return None, 0

    best_match, best_score = scores[0]

    if best_score < FUZZY_THRESHOLD:
        return None, best_score

    if len(scores) > 1:

        second_best_score = scores[1][1]

        if best_score - second_best_score < MIN_SCORE_DIFFERENCE:
            return None, best_score

    return best_match, best_score


def auto_correct_label(value, allow_actions=False):

    if is_valid_label(value):
        return value, False

    if allow_actions and value in ACTIONS:
        return value, False

    # --------------------------------------------------------
    # SPECIAL CASE: obj_c_x common spelling mistakes
    # --------------------------------------------------------

    # Case 1: obj_x -> obj_c_x
    # Example: obj_25 -> obj_c_25

    match = re.fullmatch(r"obj_([0-9]+)", value)

    if match:
        number = match.group(1)
        return f"obj_c_{number}", True

    # Case 2: obj_cx -> obj_c_x
    # Example: obj_c25 -> obj_c_25

    match = re.fullmatch(r"obj_c([0-9]+)", value)

    if match:
        number = match.group(1)
        return f"obj_c_{number}", True

    # --------------------------------------------------------
    # REGULAR FUZZY SPELLING CORRECTION
    # --------------------------------------------------------

    # Labels with integer suffixes.
    match = re.fullmatch(r"(.+)_([0-9]+)", value)

    if match:

        prefix = match.group(1)
        number = match.group(2)

        best_match, score = get_best_match(
            prefix, LABEL_PREFIXES
        )

        if best_match is not None:
            return f"{best_match}_{number}", True

        return value, False

    # Fixed labels and special commands.
    candidates = list(FIXED_LABELS)

    if allow_actions:
        candidates.extend(ACTIONS)

    best_match, score = get_best_match(
        value, candidates
    )

    if best_match is not None:
        return best_match, True

    return value, False



# ============================================================
# LINE UTILITIES
# ============================================================

def separate_line_ending(line):

    if line.endswith("\r\n"):
        return line[:-2], "\r\n"

    if line.endswith("\n") or line.endswith("\r"):
        return line[:-1], line[-1]

    return line, ""


def count_newlines(text):

    return len(re.findall(r"\r\n|\r|\n", text))


# ============================================================
# PROCESS TXT CONTENT
# ============================================================


def process_text(original_content):

    lines = original_content.splitlines(keepends=True)

    # --------------------------------------------------------
    # Find stopping marker.
    # --------------------------------------------------------

    marker_index = None

    for index, line in enumerate(lines):

        line_content, _ = separate_line_ending(line)

        if line_content.strip(EDGE_CHARACTERS).casefold() == STOP_MARKER:
            marker_index = index
            break

    if marker_index is None:

        prefix_lines = lines
        remaining_content = ""
        marker_found = False
        removed_blank_lines = 0

    else:

        prefix_lines = lines[:marker_index]
        remaining_content = "".join(lines[marker_index:])
        marker_found = True

        # ----------------------------------------------------
        # Ensure exactly 2 blank lines before the marker.
        # ----------------------------------------------------

        trailing_blank_count = 0

        while prefix_lines:

            last_body, _ = separate_line_ending(prefix_lines[-1])

            if last_body.strip(EDGE_CHARACTERS) != "":
                break

            prefix_lines = prefix_lines[:-1]
            trailing_blank_count += 1

        # Only count excess blank lines as removed.
        removed_blank_lines = max(0, trailing_blank_count - 2)

    # Determine the line-ending format for added blank lines.
    default_line_ending = "\n"

    for line in lines:

        _, ending = separate_line_ending(line)

        if ending:
            default_line_ending = ending
            break

    # --------------------------------------------------------
    # Initialize counters and collections.
    # --------------------------------------------------------

    insufficient_data_warnings = 0
    removed_line_details = []

    uppercase_corrections = 0
    formatting_corrections = 0
    punctuation_corrections = 0
    syntax_corrections = 0

    spelling_corrections = []
    errors = []

    normalized_lines = []
    normalized_line_numbers = []

    # Lines with warnings should not be processed again
    # during syntax validation.
    warning_line_numbers = set()

    # --------------------------------------------------------
    # Process annotation lines.
    # --------------------------------------------------------

    for index, line in enumerate(prefix_lines):

        line_number = index + 1

        body, line_ending = separate_line_ending(line)

        # ----------------------------------------------------
        # Case 1: Remove completely empty lines.
        # ----------------------------------------------------

        if body.strip(EDGE_CHARACTERS) == "":

            removed_blank_lines += 1

            removed_line_details.append({
                "line": line_number,
                "content": body,
                "reason": "Dòng trống"
            })

            continue

        original_fields = body.split(",")

        fields = [
            field.strip(EDGE_CHARACTERS)
            for field in original_fields
        ]

        # ----------------------------------------------------
        # Case 2: Fix number_a-number_b syntax.
        #
        # Example:
        # label_a,label_b,100-200
        #
        # Becomes:
        # label_a,label_b,100,200
        # ----------------------------------------------------

        if len(fields) == 3:

            range_value = fields[2]

            # Allow trailing punctuation after the range.
            cleaned_range = range_value.rstrip(
                TRAILING_PUNCTUATION
            )

            range_match = re.fullmatch(
                r"([0-9]+)\s*-\s*([0-9]+)",
                cleaned_range
            )

            if range_match:

                if cleaned_range != range_value:
                    punctuation_corrections += 1

                if fields != original_fields:
                    formatting_corrections += 1

                fields = [
                    fields[0],
                    fields[1],
                    range_match.group(1),
                    range_match.group(2)
                ]

                syntax_corrections += 1

        # ----------------------------------------------------
        # Case 3: Keep insufficient-data lines and warn.
        #
        # Only completely empty lines are removed.
        # Non-empty lines with missing fields are preserved.
        # ----------------------------------------------------

        insufficient_data = (
            len(fields) < 4
            or (
                len(fields) == 4
                and any(field == "" for field in fields)
            )
        )

        if insufficient_data:

            insufficient_data_warnings += 1

            if len(fields) < 4:

                warning_message = (
                    f"Nghi ngờ thiếu dữ liệu: thấy {len(fields)} "
                    f"dữ liệu, kì vọng 4. "
                    "Kiểm tra lại thông tin của dòng này."
                )

            else:

                empty_columns = [
                    str(i + 1)
                    for i, field in enumerate(fields)
                    if field == ""
                ]

                warning_message = (
                    "Thiếu dữ liệu "
                    f"(column(s): {', '.join(empty_columns)}). "
                    "Kiểm tra lại thông tin của dòng này."
                )

            errors.append({
                "line": line_number,
                "severity": "warning",
                "content": body,
                "message": warning_message
            })

            warning_line_numbers.add(line_number)

            # Preserve the original line.
            normalized_lines.append(line)
            normalized_line_numbers.append(line_number)

            continue

        # ----------------------------------------------------
        # Case 4: Remove trailing punctuation.
        #
        # Only applied to lines that have sufficient data.
        # ----------------------------------------------------

        body_without_spaces = body.rstrip(EDGE_CHARACTERS)

        cleaned_body = body_without_spaces.rstrip(
            TRAILING_PUNCTUATION
        )

        if cleaned_body != body_without_spaces:
            punctuation_corrections += 1

        # Split and normalize fields again after punctuation removal.
        original_fields = cleaned_body.split(",")

        fields = [
            field.strip(EDGE_CHARACTERS)
            for field in original_fields
        ]

        if fields != original_fields:
            formatting_corrections += 1

        # ----------------------------------------------------
        # Convert the first two fields to lowercase.
        # ----------------------------------------------------

        for i in range(min(2, len(fields))):

            if fields[i] != fields[i].lower():

                uppercase_corrections += 1
                fields[i] = fields[i].lower()

        # ----------------------------------------------------
        # Correct first label.
        # ----------------------------------------------------

        if len(fields) >= 1:

            old_label = fields[0]

            corrected, was_corrected = auto_correct_label(
                old_label,
                allow_actions=False
            )

            if was_corrected:

                fields[0] = corrected

                spelling_corrections.append({
                    "line": line_number,
                    "column": 1,
                    "old": old_label,
                    "new": corrected
                })

        # ----------------------------------------------------
        # Correct second label or command.
        # ----------------------------------------------------

        if len(fields) >= 2:

            old_label = fields[1]

            corrected, was_corrected = auto_correct_label(
                old_label,
                allow_actions=True
            )

            if was_corrected:

                fields[1] = corrected

                spelling_corrections.append({
                    "line": line_number,
                    "column": 2,
                    "old": old_label,
                    "new": corrected
                })

        # ----------------------------------------------------
        # Save corrected line.
        # ----------------------------------------------------

        normalized_lines.append(
            ",".join(fields) + line_ending
        )

        normalized_line_numbers.append(line_number)

    cleaned_prefix = "".join(normalized_lines)

    # --------------------------------------------------------
    # Construct final output.
    # --------------------------------------------------------

    if marker_found:

        # Always insert exactly 2 blank lines before the marker.
        cleaned_content = (
            cleaned_prefix
            + default_line_ending * 2
            + remaining_content
        )

    else:

        cleaned_content = cleaned_prefix

    # --------------------------------------------------------
    # Validate syntax.
    # --------------------------------------------------------

    checked_lines = 0

    for index, line in enumerate(normalized_lines):

        line_number = normalized_line_numbers[index]

        # These lines already have warnings.
        if line_number in warning_line_numbers:
            continue

        body, _ = separate_line_ending(line)

        checked_lines += 1

        fields = body.split(",")

        if len(fields) != 4:

            errors.append({
                "line": line_number,
                "severity": "error",
                "message": (
                    f"Kì vọng 4 dữ liệu, tìm thấy {len(fields)}."
                )
            })

            continue

        label_a, label_b, number_a, number_b = fields

        if not is_valid_label(label_a):

            errors.append({
                "line": line_number,
                "severity": "error",
                "message": f"Label đầu không hợp lệ: '{label_a}'."
            })

        if not is_valid_second_field(label_b):

            errors.append({
                "line": line_number,
                "severity": "error",
                "message": (
                    f"Label 2/lệnh không hợp lệ: '{label_b}'."
                )
            })

        if not INTEGER_PATTERN.fullmatch(number_a):

            errors.append({
                "line": line_number,
                "severity": "error",
                "message": (
                    f"Sai kiểu dữ liệu: '{number_a}'."
                )
            })

        if not INTEGER_PATTERN.fullmatch(number_b):

            errors.append({
                "line": line_number,
                "severity": "error",
                "message": (
                    f"Sai kiểu dữ liệu: '{number_b}'."
                )
            })

    # Keep warnings and errors in original line order.
    errors.sort(key=lambda issue: issue["line"])

    # --------------------------------------------------------
    # Return processing results.
    # --------------------------------------------------------

    stats = {
        "checked_lines": checked_lines,
        "uppercase_corrections": uppercase_corrections,
        "formatting_corrections": formatting_corrections,
        "punctuation_corrections": punctuation_corrections,
        "syntax_corrections": syntax_corrections,
        "spelling_corrections": len(spelling_corrections),
        "removed_blank_lines": removed_blank_lines,
        "insufficient_data_warnings": insufficient_data_warnings,
        "removed_line_details": removed_line_details,
        "warning_count": sum(
            1 for issue in errors
            if issue.get("severity") == "warning"
        ),
        "error_count": sum(
            1 for issue in errors
            if issue.get("severity", "error") == "error"
        ),
        "marker_found": marker_found
    }

    return (
        cleaned_content,
        stats,
        spelling_corrections,
        errors
    )


def sort_annotation_content(content):

    lines = content.splitlines(keepends=True)

    # Find the stopping marker.
    marker_index = None

    for index, line in enumerate(lines):

        body, _ = separate_line_ending(line)

        if body.strip(EDGE_CHARACTERS).casefold() == STOP_MARKER:
            marker_index = index
            break

    # Separate annotation content from the report.
    if marker_index is not None:

        annotation_lines = lines[:marker_index]
        remaining_content = "".join(lines[marker_index:])

        # Remove the two intentional blank lines from
        # the sortable section.
        while annotation_lines:

            body, _ = separate_line_ending(annotation_lines[-1])

            if body.strip(EDGE_CHARACTERS) != "":
                break

            annotation_lines.pop()

    else:

        annotation_lines = lines
        remaining_content = ""

    # Detect the original line-ending format.
    line_ending = "\n"

    for line in lines:

        _, ending = separate_line_ending(line)

        if ending:
            line_ending = ending
            break

    # Create sorting keys.
    sortable_lines = []

    for index, line in enumerate(annotation_lines):

        body, _ = separate_line_ending(line)

        fields = body.split(",")

        label = fields[0].strip(EDGE_CHARACTERS) if fields else ""

        # Extract the numeric ID at the end of the first label.
        match = re.search(r"_(\d+)$", label)

        if match:

            id_number = int(match.group(1))

            sort_key = (
                0,
                id_number,
                label.casefold(),
                index
            )

        else:

            # Labels without numeric IDs, such as "face",
            # are placed after numbered labels.
            sort_key = (
                1,
                0,
                label.casefold(),
                index
            )

        sortable_lines.append((sort_key, body))

    # Sort by numeric ID.
    sortable_lines.sort(key=lambda item: item[0])

    sorted_bodies = [
        item[1] for item in sortable_lines
    ]

    # Reconstruct the sorted annotation section.
    if marker_index is not None:

        sorted_prefix = "".join(
            body + line_ending
            for body in sorted_bodies
        )

        # Keep exactly two blank lines before the marker.
        return (
            sorted_prefix
            + line_ending * 2
            + remaining_content
        )

    else:

        sorted_content = line_ending.join(sorted_bodies)

        # Preserve whether the original file ended with a newline.
        if content.endswith(("\n", "\r")) and sorted_bodies:
            sorted_content += line_ending

        return sorted_content


def create_sorted_download(results):

    # Single file: return a sorted TXT file.
    if len(results) == 1:

        sorted_content = sort_annotation_content(
            results[0]["cleaned_content"]
        )

        return sorted_content.encode("utf-8")

    # Multiple files: return a ZIP containing sorted TXT files.
    output = io.BytesIO()

    with zipfile.ZipFile(
        output,
        "w",
        compression=zipfile.ZIP_DEFLATED
    ) as zip_file:

        used_names = set()

        for result in results:

            sorted_content = sort_annotation_content(
                result["cleaned_content"]
            )

            filename = (
                f"{Path(result['filename']).stem}_sorted.txt"
            )

            # Avoid duplicate names inside the ZIP.
            base_name = filename
            counter = 2

            while filename in used_names:

                filename = (
                    f"{Path(result['filename']).stem}_{counter}_sorted.txt"
                )

                counter += 1

            used_names.add(filename)

            zip_file.writestr(
                filename,
                sorted_content
            )

    return output.getvalue()


# ============================================================
# GENERATE PROCESSING REPORT
# ============================================================

def generate_report(results):

    report = []

    report.append("REPORT")
    report.append("=" * 60)

    for result in results:

        report.append("")
        report.append(f"FILE: {result['filename']}")
        report.append("-" * 60)

        stats = result["stats"]

        report.append(
            f"Số dòng đã kiểm tra: {stats['checked_lines']}"
        )

        report.append(
            f"Lỗi chính tả: {stats['spelling_corrections']}"
        )

        report.append(
            f"Lỗi format: {stats['formatting_corrections']}"
        )

        report.append(
            f"Lỗi viết hoa: {stats['uppercase_corrections']}"
        )

        report.append(
            f"Các dòng trống đã bỏ: {stats['removed_blank_lines']}"
        )

        report.append(
            f"Các dấu câu dư đã loại bỏ: "
            f"{stats['punctuation_corrections']}"
        )

        report.append(
            f"Lỗi còn lại: {stats['error_count']}"
        )

        report.append(
            f"Stop marker found: {stats['marker_found']}"
        )

        if result["corrections"]:

            report.append("\nLỖI CHÍNH TẢ:")

            for correction in result["corrections"]:

                report.append(
                    f"Line {correction['line']}, "
                    f"Column {correction['column']}: "
                    f"{correction['old']} -> {correction['new']}"
                )

        if result["errors"]:

            report.append("\nLỖI CÒN LẠI:")

            for error in result["errors"]:

                report.append(
                    f"Line {error['line']}: {error['message']}"
                )

        else:

            report.append("\nKhông tìm thấy lỗi.")

    return "\n".join(report)


# ============================================================
# CREATE DOWNLOAD FILES
# ============================================================

def create_download(results):

    # A single file is downloaded directly.
    if len(results) == 1:

        result = results[0]

        return (
            result["cleaned_content"].encode("utf-8"),
            result["download_name"],
            "text/plain"
        )

    # Multiple files are packaged into a ZIP.
    zip_buffer = io.BytesIO()

    with zipfile.ZipFile(
        zip_buffer,
        "w",
        compression=zipfile.ZIP_DEFLATED
    ) as zip_file:

        for result in results:

            zip_file.writestr(
                result["download_name"],
                result["cleaned_content"].encode("utf-8")
            )

        zip_file.writestr(
            "processing_report.txt",
            generate_report(results)
        )

    return (
        zip_buffer.getvalue(),
        "corrected_txt_files.zip",
        "application/zip"
    )


# ============================================================
# STREAMLIT USER INTERFACE
# ============================================================

st.title("📝 Tool kiểm tra và sửa các lỗi thường gặp trong file Annotation")

st.markdown(
    """ 
    Upload file annotation (file txt) để hệ thống tự động kiểm tra và sửa các lỗi sau:

    - Sai chính tả trong các labels.
    - Các khoảng trắng sai quy chuẩn.
    - Sai syntax.

    Tool chỉ kiểm tra trước phần `preannotation quality report`.

    Dữ liệu chính xác là dữ liệu trong file được tải về từ web. Sử dụng file từ web để đưa lên server(nhớ đổi lại tên cho đúng quy chuẩn).

    Trước khi đưa lên web, kiểm tra lại với file gốc xem có bị thiếu thông tin gì không.
    """
)

st.divider()

# File uploader.
uploaded_files = st.file_uploader(
    "Upload TXT files",
    type=["txt"],
    accept_multiple_files=True,
    help="Có thể upload 1 hoặc nhiều file TXT."
)

# Invalidate old results if the uploaded files change.
if "results" not in st.session_state:
    st.session_state.results = None

current_signature = tuple(
    (
        file.name,
        hashlib.sha256(file.getvalue()).hexdigest()
    )
    for file in uploaded_files
) if uploaded_files else ()

if st.session_state.get("upload_signature") != current_signature:

    st.session_state.upload_signature = current_signature
    st.session_state.results = None


# Process button.
if st.button(
    "🔍 Kiểm tra và chỉnh sửa files",
    type="primary",
    use_container_width=True
):

    if not uploaded_files:

        st.warning("Vui lòng upload file.")

    else:

        processed_results = []

        used_names = set()

        progress_bar = st.progress(0)

        status_text = st.empty()

        total_files = len(uploaded_files)

        for index, uploaded_file in enumerate(uploaded_files):

            status_text.write(
                f"Processing {uploaded_file.name} "
                f"({index + 1}/{total_files})..."
            )

            try:

                original_content = uploaded_file.getvalue().decode(
                    "utf-8"
                )

            except UnicodeDecodeError:

                st.error(
                    f"Could not read {uploaded_file.name}: "
                    "The file is not valid UTF-8 text."
                )

                progress_bar.progress(
                    (index + 1) / total_files
                )

                continue

            (
                cleaned_content,
                stats,
                corrections,
                errors
            ) = process_text(original_content)

            # Generate a unique output filename.
            original_stem = Path(
                uploaded_file.name
            ).stem

            base_name = f"{original_stem}_corrected"

            download_name = f"{base_name}.txt"

            counter = 1

            while download_name.lower() in used_names:

                download_name = (
                    f"{base_name}_{counter}.txt"
                )

                counter += 1

            used_names.add(download_name.lower())

            processed_results.append({

                "filename": uploaded_file.name,

                "download_name": download_name,

                "cleaned_content": cleaned_content,

                "stats": stats,

                "corrections": corrections,

                "errors": errors

            })

            progress_bar.progress(
                (index + 1) / total_files
            )

        status_text.empty()
        progress_bar.empty()

        st.session_state.results = processed_results


# ============================================================
# DISPLAY RESULTS
# ============================================================

results = st.session_state.results

if results is not None:

    st.divider()

    if not results:

        st.error("No files could be processed successfully.")

    else:

        # Summary statistics.
        total_files = len(results)

        total_corrections = sum(
            r["stats"]["spelling_corrections"]
            for r in results
        )

        total_errors = sum(
            r["stats"]["error_count"]
            for r in results
        )

        total_lines = sum(
            r["stats"]["checked_lines"]
            for r in results
        )

        st.subheader("📊 Processing Summary")

        col1, col2, col3, col4 = st.columns(4)

        col1.metric("Số file đưa vào", total_files)

        col2.metric("Số dòng đã kiểm tra", total_lines)

        col3.metric("Lỗi chính tả", total_corrections)

        col4.metric("Lỗi còn lại", total_errors)

        # Individual file results.
        st.subheader("📁 Kết quả kiểm tra từng file")

        for result in results:

            stats = result["stats"]

            status = (
                "✅ Không còn lỗi nào"
                if stats["error_count"] == 0
                else "⚠️ Phát hiện lỗi chưa xử lý được"
            )

            with st.expander(
                f"{status} — {result['filename']}"
            ):

                st.write(
                    f"**Output file:** {result['download_name']}"
                )

                st.write(
                    f"Số dòng đã kiểm tra: {stats['checked_lines']}"
                )

                st.write(
                    f"Lỗi viết hoa đã sửa: "
                    f"{stats['uppercase_corrections']}"
                )

                st.write(
                    f"Lỗi format đã sửa: "
                    f"{stats['formatting_corrections']}"
                )

                st.write(
                    f"Lỗi chính tả đã sửa: "
                    f"{stats['spelling_corrections']}"
                )

                st.write(
                    f"Dòng không có dữ liệu đã loại bỏ: "
                    f"{stats['removed_blank_lines']}"
                )

                st.write(
                    f"Các dấu câu dư thừa đã loại bỏ: "
                    f"{stats['punctuation_corrections']}"
                )

                if not stats["marker_found"]:

                    st.warning(
                        "Không phát hiện cụm preannotation quality report. "
                        "Thêm cụm preannotation quality report vào file, sau đó lưu lại file, và upload file lên kiểm tra lại."
                    )

                if result["corrections"]:

                    st.markdown("**Lỗi chính tả:**")

                    for correction in result["corrections"]:

                        st.write(
                            f"- Line {correction['line']}: "
                            f"`{correction['old']}` → "
                            f"`{correction['new']}`"
                        )

                if result["errors"]:

                    for issue in result["errors"]:

                        message = f"Line {issue['line']}: {issue['message']}"

                        if issue.get("severity") == "warning":

                            st.warning(message)

                            if "content" in issue:
                                st.caption("Nội dung dòng::")
                                st.code(repr(issue["content"]))

                        else:

                            st.error(message)

                # Display removed lines and their reasons.
                removed_details = result["stats"].get(
                    "removed_line_details", []
                )

                if removed_details:

                    st.subheader("Removed Lines")

                    for item in removed_details:

                        st.write(
                            f"Line {item['line']}: {item['reason']}"
                        )

                        st.code(repr(item["content"]))

                else:

                    st.success(
                        "Không còn lỗi trong file."
                    )

        # Download corrected files.
        st.divider()

        st.subheader("📥 Download file đạt chuẩn")

        download_data, download_name, mime_type = (
            create_download(results)
        )

        st.download_button(
            label=(
                "⬇️ Download file"
                if len(results) == 1
                else "⬇️ Download tất cả files (ZIP)"
            ),
            data=download_data,
            file_name=download_name,
            mime=mime_type,
            type="primary",
            use_container_width=True
        )

        # Prepare sorted download.
        sorted_data = create_sorted_download(results)

        if len(results) == 1:

            sorted_filename = (
                f"{Path(results[0]['filename']).stem}_sorted.txt"
            )

            sorted_mime = "text/plain"

        else:

            sorted_filename = "sorted_annotations.zip"

            sorted_mime = "application/zip"


        st.download_button(
            label="Download file đã sorted (chỉ dùng nếu thứ tự lệnh không quan trọng)",
            data=sorted_data,
            file_name=sorted_filename,
            mime=sorted_mime,
            key="download_sorted_annotations"
        )

        # Download processing report.
        report = generate_report(results)

        st.download_button(
            label="📄 Download Processing Report",
            data=report.encode("utf-8"),
            file_name="processing_report.txt",
            mime="text/plain",
            use_container_width=True
        )

        with st.expander("View complete processing report"):

            st.text_area(
                "Processing Report",
                report,
                height=350,
                disabled=True
            )